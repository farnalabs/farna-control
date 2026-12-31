"""KEYS-05 — key lifecycle automation and offboarding reconciliation.

Three metadata-only lifecycle actions run for an organisation:

* **scheduled rotation** — a key may carry ``rotation_interval_days``; once
  ``rotation_due_at`` has passed, the automation mints a replacement with the
  same owner, role, scope, grants and lifetime, revokes the old key with
  ``key_rotation`` and returns the new secret material once to the caller
  (never persisted or logged);
* **expiry notices** — an active key inside the expiry-notice window gets one
  in-app notification (to a live human owner, otherwise to org admins) and is
  stamped ``expiry_notice_sent_at`` so repeated sweeps do not duplicate it;
* **offboarding reconciliation** — an active key whose owner is no longer an
  active identity in the organisation is reported as orphaned (with per-field
  provenance) and revoked with ``account_decommissioned``.

Identity-provider deprovisioning (SCIM ``active=false`` / ``DELETE``) revokes
the account's keys immediately in the same transaction through
``farna.db.crud.api_key.revoke_keys_for_deprovisioned_identity``; this module's
orphan reconciliation is the safety net for identities that drifted or were
deactivated outside the IdP path.

Every function accepts the caller's session so the same code runs in the unit
SSA, the real-Postgres integration suite, the SCIM seam and the SAQ system
cron. The production sweep (``run_key_lifecycle_sweep``) owns its transactions:
a rotation is committed per key BEFORE the one-time secret email is sent, and
a delivery failure compensates by restoring the old key and dropping the
undelivered replacement; a later failure (another key, a notice or the audit
append) can never roll back a rotation whose email was already sent. No
function here persists or logs a raw API key value; the only raw secret is the
one-time ``RotatedKey.full_key`` returned to the caller.
"""

from __future__ import annotations

import asyncio
import html
import logging
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import and_, func, literal, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import defer

from farna.auth.api_key import (
    _RUN_API_KEY_NAME_LIKE,
    SERVICE_KEY_MAX_TTL_DAYS,
    ApiKeyLifecyclePolicyError,
    create_api_key,
)
from farna.auth.permissions import parse_grants
from farna.core.capability_manifest.provenance import ProvenanceClass, ProvenanceRecord
from farna.db.crud.break_glass_deny import denied_predicate, is_break_glass_denied
from farna.db.crud.notifications import create_notification
from farna.db.models.account import KIND_HUMAN, KIND_SERVICE, Account
from farna.db.models.api_key import (
    REVOCATION_REASON_ACCOUNT_DECOMMISSIONED,
    REVOCATION_REASON_KEY_ROTATION,
    OrgApiKey,
)
from farna.db.models.org_membership import OrgMembership

_log = logging.getLogger(__name__)

#: Send a notice once a live key enters this many days before ``expires_at``.
EXPIRY_NOTICE_WINDOW_DAYS = 7
#: In-app notification category for an expiry notice. Emitted directly by the
#: lifecycle sweep (targeted at the owner or org admins), not through the
#: global webhook event registry.
EXPIRY_NOTICE_CATEGORY = "api_key.expiring"
#: Retention of the expiry-notice in-app row.
EXPIRY_NOTICE_TTL_DAYS = 30
#: Default lifetime used when a rotated key's original lifetime cannot be
#: derived (e.g. legacy row with a missing created timestamp).
_DEFAULT_KEY_LIFETIME = timedelta(days=365)
#: Stored action URL for lifecycle notices (the API-key management page).
_API_KEY_SETTINGS_PATH = "/settings/mcp"

_IDENTITY_STATE_ACTIVE = "active"
_IDENTITY_STATE_ACCOUNT_DECOMMISSIONED = "account_decommissioned"
_IDENTITY_STATE_ACCOUNT_INACTIVE = "account_inactive"
_IDENTITY_STATE_MEMBERSHIP_DEACTIVATED = "membership_deactivated"
_IDENTITY_STATE_BREAK_GLASS_DENIED = "break_glass_denied"
_IDENTITY_STATE_MISSING_MEMBERSHIP = "missing_membership"
_IDENTITY_STATE_MISSING_ACCOUNT = "missing_account"


@dataclass(frozen=True)
class RotatedKey:
    """A rotated key and the one-time replacement secret material.

    ``full_key`` is returned to the caller once and is never stored or logged.
    """

    old_key_id: uuid.UUID
    key: OrgApiKey
    full_key: str
    interval_days: int


@dataclass(frozen=True)
class ScheduledRotationResult:
    rotated: tuple[RotatedKey, ...]

    @property
    def count(self) -> int:
        return len(self.rotated)


@dataclass(frozen=True)
class ExpiryNotice:
    key_id: uuid.UUID
    owner_account_id: uuid.UUID
    scope: str
    target_user_id: uuid.UUID | None
    expires_at: datetime


@dataclass(frozen=True)
class ExpiryNoticeResult:
    notices: tuple[ExpiryNotice, ...]

    @property
    def count(self) -> int:
        return len(self.notices)


@dataclass(frozen=True)
class OrphanedKeyEntry:
    key_id: uuid.UUID
    name: str
    role: str
    scope: str
    lookup_prefix_masked: str
    owner_account_id: uuid.UUID
    owner_display_name: str | None
    owner_kind: str | None
    identity_state: str
    expires_at: datetime | None
    last_used_at: datetime | None
    field_provenance: tuple[ProvenanceRecord, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "key_id": str(self.key_id),
            "name": self.name,
            "role": self.role,
            "scope": self.scope,
            "lookup_prefix": self.lookup_prefix_masked,
            "owner_account_id": str(self.owner_account_id),
            "owner_display_name": self.owner_display_name,
            "owner_kind": self.owner_kind,
            "identity_state": self.identity_state,
            "expires_at": self.expires_at.isoformat() if self.expires_at else None,
            "last_used_at": self.last_used_at.isoformat() if self.last_used_at else None,
            "field_provenance": [record.model_dump(mode="json") for record in self.field_provenance],
        }


@dataclass(frozen=True)
class OrphanedKeyReport:
    organisation_id: uuid.UUID
    generated_at: datetime
    keys_evaluated: int
    active_identities: int
    reconciled_active_keys: int
    orphaned_keys: tuple[OrphanedKeyEntry, ...]
    provenance: tuple[ProvenanceRecord, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "organisation_id": str(self.organisation_id),
            "generated_at": self.generated_at.isoformat(),
            "keys_evaluated": self.keys_evaluated,
            "active_identities": self.active_identities,
            "reconciled_active_keys": self.reconciled_active_keys,
            "orphaned_keys": [entry.to_dict() for entry in self.orphaned_keys],
            "provenance": [record.model_dump(mode="json") for record in self.provenance],
        }


@dataclass(frozen=True)
class OrphanReconciliationResult:
    report: OrphanedKeyReport
    revoked_key_ids: tuple[uuid.UUID, ...]
    revoked_count: int


@dataclass(frozen=True)
class KeyLifecycleRunResult:
    organisation_id: uuid.UUID
    orphan_reconciliation: OrphanReconciliationResult
    rotation: ScheduledRotationResult
    expiry_notices: ExpiryNoticeResult
    failed_stages: tuple[str, ...] = ()

    @property
    def has_actions(self) -> bool:
        return bool(self.orphan_reconciliation.revoked_count or self.rotation.count or self.expiry_notices.count)

    def summary(self) -> dict[str, Any]:
        """Metadata-only summary suitable for a system audit payload or log."""
        return {
            "rotated": self.rotation.count,
            "rotated_key_ids": [str(item.key.id) for item in self.rotation.rotated],
            "expiry_notices": self.expiry_notices.count,
            "expiry_noticed_key_ids": [str(notice.key_id) for notice in self.expiry_notices.notices],
            "orphaned_keys_found": len(self.orphan_reconciliation.report.orphaned_keys),
            "orphaned_keys_revoked": self.orphan_reconciliation.revoked_count,
            "orphaned_key_ids": [str(key_id) for key_id in self.orphan_reconciliation.revoked_key_ids],
            "failed_stages": list(self.failed_stages),
        }


def _as_utc(value: datetime | None) -> datetime | None:
    """Normalise a DB datetime (SQLite strips tzinfo) to an aware UTC value."""
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _mask_lookup_prefix(lookup_prefix: str) -> str:
    return f"mk_{lookup_prefix}****"


def _masked_prefix(key: OrgApiKey) -> str:
    return _mask_lookup_prefix(key.lookup_prefix)


def _retained_lifetime(key: OrgApiKey, moment: datetime, *, is_service_owner: bool) -> timedelta:
    """Return the replacement key's lifetime, preserving the old key's span.

    Service-owned keys cap at 365 days, so a legacy longer span is clamped to
    that documented ceiling rather than failing the sweep. Human/org-owned keys
    are not capped by the service ceiling, so their original span is preserved.
    """
    created_at = _as_utc(key.created_at) or moment
    expires_at = _as_utc(key.expires_at)
    lifetime = _DEFAULT_KEY_LIFETIME if expires_at is None or expires_at <= created_at else expires_at - created_at
    if is_service_owner:
        return min(lifetime, timedelta(days=SERVICE_KEY_MAX_TTL_DAYS))
    return lifetime


def _replacement_grants(key: OrgApiKey) -> frozenset[str] | None:
    raw_grants = getattr(key, "grants", None)
    if not isinstance(raw_grants, str):
        return None
    return parse_grants(raw_grants)


def _scope_for_key(key: OrgApiKey) -> str:
    raw_scope = getattr(key, "scope", None)
    return raw_scope if isinstance(raw_scope, str) and raw_scope else "org"


def _is_live_human_owner(account: Account | None, membership: OrgMembership | None, *, now: datetime) -> bool:
    """Whether *account* is a live human owner (kind human + active identity)."""
    return account is not None and account.kind == KIND_HUMAN and _identity_state(account, membership, now=now) == _IDENTITY_STATE_ACTIVE


async def _rotation_recipients(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    key: OrgApiKey,
    now: datetime | None = None,
) -> list[str]:
    """Return the delivery recipients for a rotated key's one-time secret.

    A live human owner gets the secret at their own account email; otherwise
    (service-owned key, inactive/missing human owner) the organisation's active
    human admins receive it so an operator can hand it to the consumer.
    """
    moment = now or datetime.now(UTC)
    account = await session.get(Account, key.account_id)
    membership = (
        await session.scalar(
            select(OrgMembership).where(
                OrgMembership.account_id == account.id,
                OrgMembership.organisation_id == org_id,
            )
        )
        if account is not None
        else None
    )
    if _is_live_human_owner(account, membership, now=moment) and account is not None and isinstance(getattr(account, "email", None), str) and account.email:
        return [str(account.email)]
    rows = await session.execute(
        select(Account.email)
        .join(OrgMembership, OrgMembership.account_id == Account.id)
        .where(
            OrgMembership.organisation_id == org_id,
            OrgMembership.role == "admin",
            OrgMembership.deactivated_at.is_(None),
            Account.active.is_(True),
            Account.kind == KIND_HUMAN,
            Account.decommissioned_at.is_(None),
            ~denied_predicate(),
            Account.email.is_not(None),
        )
        .order_by(Account.email.asc())
    )
    return sorted({email for email in rows.scalars().all() if isinstance(email, str) and email})


async def _send_rotated_key_email(
    settings: Any,
    recipients: list[str],
    *,
    org_id: uuid.UUID,
    key_id: uuid.UUID,
    key_name: str,
    full_key: str,
    sender: Callable[..., bool] | None = None,
) -> bool:
    """Send the one-time rotated-key email; never persists or logs the secret."""
    email_sender: Callable[..., bool]
    if sender is not None:
        email_sender = sender
    else:
        from farna.core.email_service import send_email

        email_sender = send_email
    subject = f"Farna Control API key rotated — {key_name}"
    safe_name = html.escape(key_name)
    safe_key = html.escape(full_key)
    body_text = f'API key "{key_name}" was rotated. The previous key has been revoked.\n\nNew API key (shown once): {full_key}\n\nStore it now; it is not persisted and cannot be shown again.'
    body_html = f"<p>API key &quot;{safe_name}&quot; was rotated. The previous key has been revoked.</p><p>New API key (shown once): <code>{safe_key}</code></p><p>Store it now; it is not persisted and cannot be shown again.</p>"
    try:
        delivered = await asyncio.to_thread(email_sender, settings, recipients, subject, body_html, body_text)
    except asyncio.CancelledError:
        raise
    except Exception:
        _log.exception("api_key.rotation_delivery_failed", extra={"org_id": str(org_id), "key_id": str(key_id)})
        return False
    if not delivered:
        _log.warning("api_key.rotation_delivery_rejected", extra={"org_id": str(org_id), "key_id": str(key_id)})
    return bool(delivered)


async def deliver_rotated_key_email(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    key: OrgApiKey,
    full_key: str,
    settings: Any | None = None,
    sender: Callable[..., bool] | None = None,
    recipients: list[str] | None = None,
) -> bool:
    """Deliver a rotated key's one-time secret by email without persisting it.

    Returns ``False`` when SMTP is unconfigured, no deliverable recipient
    exists, or the send fails. The default lifecycle sweep resolves recipients
    and closes its read transaction BEFORE calling this function with
    ``recipients`` supplied, and only calls it AFTER the rotation has been
    durably committed; a failed delivery triggers the compensation path (restore the old key, drop the undelivered
    replacement) rather than rolling back an already-committed transaction.
    Never call this inside the rotation transaction: an email cannot be rolled
    back, so a send-before-commit would let a rollback strand a delivered
    secret. The raw key appears only in the transient email body; it is never
    stored, logged, or included in the audit summary.
    """
    if settings is None:
        from farna.settings import get_settings

        settings = get_settings()
    if not getattr(settings, "smtp_host", ""):
        _log.warning("api_key.rotation_delivery_disabled_no_smtp", extra={"org_id": str(org_id), "key_id": str(key.id)})
        return False
    resolved_recipients = recipients if recipients is not None else await _rotation_recipients(session, org_id=org_id, key=key)
    if not resolved_recipients:
        _log.warning("api_key.rotation_delivery_no_recipients", extra={"org_id": str(org_id), "key_id": str(key.id)})
        return False
    return await _send_rotated_key_email(
        settings,
        resolved_recipients,
        org_id=org_id,
        key_id=key.id,
        key_name=key.name,
        full_key=full_key,
        sender=sender,
    )


def _rotation_due_filters(*, org_id: uuid.UUID, moment: datetime) -> tuple[Any, ...]:
    """SQL predicates selecting active, due, unexpired user-managed keys."""
    return (
        OrgApiKey.organisation_id == org_id,
        OrgApiKey.revoked_at.is_(None),
        OrgApiKey.run_id.is_(None),
        OrgApiKey.expires_at > moment,
        ~OrgApiKey.name.like(_RUN_API_KEY_NAME_LIKE),
        OrgApiKey.rotation_interval_days.is_not(None),
        OrgApiKey.rotation_interval_days > 0,
        or_(OrgApiKey.rotation_due_at.is_(None), OrgApiKey.rotation_due_at <= moment),
    )


def _rotation_interval_if_due(key: OrgApiKey, moment: datetime) -> int | None:
    """Return the key's interval when it is due for rotation, else None."""
    interval_days = key.rotation_interval_days
    if not isinstance(interval_days, int) or interval_days < 1:
        return None
    due_at = _as_utc(key.rotation_due_at)
    if due_at is None:
        created_at = _as_utc(key.created_at)
        due_at = created_at + timedelta(days=interval_days) if created_at is not None else None
    if due_at is not None and due_at > moment:
        return None
    return interval_days


async def _rotate_key_row(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    key: OrgApiKey,
    interval_days: int,
    moment: datetime,
    pending_delivery: bool,
) -> tuple[OrgApiKey, str]:
    """Create the replacement and revoke *key* in the caller's transaction.

    When *pending_delivery* is true the replacement's ``rotation_due_at`` is
    left at *moment* (due immediately) until its secret is delivered. If the
    process dies between commit and delivery, the next sweep rotates the
    replacement again and re-delivers a fresh secret instead of stranding the
    owner with a key nobody received.
    """
    is_service_owner = False
    owner = await session.get(Account, key.account_id)
    if owner is not None and getattr(owner, "kind", None) == KIND_SERVICE:
        is_service_owner = True
    replacement, full_key = await create_api_key(
        session,
        org_id=org_id,
        name=key.name,
        role=key.role,
        account_id=key.account_id,
        team_id=key.team_id,
        expires_at=moment + _retained_lifetime(key, moment, is_service_owner=is_service_owner),
        scope=_scope_for_key(key),
        grants=_replacement_grants(key),
        rotation_interval_days=interval_days,
    )
    replacement.rotation_due_at = moment if pending_delivery else moment + timedelta(days=interval_days)
    key.revoked_at = moment
    key.revocation_reason = REVOCATION_REASON_KEY_ROTATION
    await session.flush()
    return replacement, full_key


async def run_scheduled_rotation(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    now: datetime | None = None,
    limit: int = 100,
    key_id: uuid.UUID | None = None,
    pending_delivery: bool = False,
) -> ScheduledRotationResult:
    """Rotate active, unexpired keys whose scheduled rotation is due in this transaction.

    Performs the rotation in the caller's transaction and sends no email. The
    replacement keeps the old key's owner, name, role, scope, team and grant
    set, receives a fresh lifetime, and inherits the same rotation interval.
    The old key is revoked in the same transaction with ``key_rotation`` so
    the replacement is immediate and the old secret stops validating at once.
    An already-expired key is never rotated (rotation must not revive an
    expired credential). ``full_key`` is returned once to the caller and is
    never written to the database or logs.

    ``key_id`` narrows the sweep to one key under a row lock (used by the
    per-key committed sweep); ``pending_delivery`` leaves the replacement due
    immediately until its one-time secret is delivered. Production email
    delivery lives in :func:`run_key_lifecycle_sweep`, which commits each
    rotation before sending and compensates on delivery failure; an email
    callback is deliberately not accepted here because it would run inside a
    rollback-capable transaction.
    """
    moment = now or datetime.now(UTC)
    stmt = select(OrgApiKey).where(*_rotation_due_filters(org_id=org_id, moment=moment))
    if key_id is not None:
        stmt = stmt.where(OrgApiKey.id == key_id).with_for_update()
    stmt = stmt.order_by(OrgApiKey.created_at.asc(), OrgApiKey.id.asc()).limit(limit)
    keys = list((await session.execute(stmt)).scalars().all())
    rotated: list[RotatedKey] = []
    for key in keys:
        row_id = key.id
        interval_days = _rotation_interval_if_due(key, moment)
        if interval_days is None:
            continue
        async with session.begin_nested():
            replacement, full_key = await _rotate_key_row(
                session,
                org_id=org_id,
                key=key,
                interval_days=interval_days,
                moment=moment,
                pending_delivery=pending_delivery,
            )
        rotated.append(
            RotatedKey(
                old_key_id=row_id,
                key=replacement,
                full_key=full_key,
                interval_days=interval_days,
            )
        )
        _log.info(
            "api_key.scheduled_rotation",
            extra={
                "org_id": str(org_id),
                "old_key_id": str(row_id),
                "new_key_id": str(replacement.id),
                "lookup_prefix": _masked_prefix(replacement),
            },
        )
    return ScheduledRotationResult(rotated=tuple(rotated))


async def _commit_rotation_for_key(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    org_id: uuid.UUID,
    key_id: uuid.UUID,
    moment: datetime,
) -> tuple[uuid.UUID, OrgApiKey, str, int] | None:
    """Rotate one due key in its own committed transaction.

    Returns ``(old_key_id, replacement, full_key, interval_days)`` after the
    commit, or None when the key is no longer due (re-checked under a row
    lock so concurrent sweeps cannot double-rotate).
    """
    async with session_factory() as session, session.begin():
        result = await run_scheduled_rotation(
            session,
            org_id=org_id,
            now=moment,
            limit=1,
            key_id=key_id,
            pending_delivery=True,
        )
        if result.count == 0:
            return None
        rotated = result.rotated[0]
        return rotated.old_key_id, rotated.key, rotated.full_key, rotated.interval_days


async def _restore_old_key_and_drop_replacement(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    old_key_id: uuid.UUID,
    replacement_id: uuid.UUID,
    moment: datetime,
) -> bool:
    """Undo one committed rotation whose secret could not be delivered.

    Only reverses the exact rotation this sweep performed (old key revoked at
    *moment* with ``key_rotation``); if something else has changed the old key
    in the meantime the compensation is skipped and logged, never forced.
    """
    old_key = await session.get(OrgApiKey, old_key_id)
    replacement = await session.get(OrgApiKey, replacement_id)
    old_is_our_rotation = old_key is not None and old_key.organisation_id == org_id and old_key.revoked_at is not None and old_key.revocation_reason == REVOCATION_REASON_KEY_ROTATION and _as_utc(old_key.revoked_at) == moment
    if not old_is_our_rotation:
        return False
    assert old_key is not None
    old_key.revoked_at = None
    old_key.revocation_reason = None
    if replacement is not None and replacement.organisation_id == org_id and replacement.revoked_at is None:
        await session.delete(replacement)
    await session.flush()
    return True


async def _compensate_failed_delivery(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    org_id: uuid.UUID,
    old_key_id: uuid.UUID,
    replacement_id: uuid.UUID,
    moment: datetime,
) -> None:
    """Compensate a committed rotation whose replacement secret was not delivered."""
    extra = {
        "org_id": str(org_id),
        "old_key_id": str(old_key_id),
        "new_key_id": str(replacement_id),
    }
    try:
        async with session_factory() as session, session.begin():
            compensated = await _restore_old_key_and_drop_replacement(
                session,
                org_id=org_id,
                old_key_id=old_key_id,
                replacement_id=replacement_id,
                moment=moment,
            )
    except asyncio.CancelledError:
        raise
    except Exception:
        _log.exception("api_key.scheduled_rotation_compensation_failed", extra=extra)
        return
    if not compensated:
        _log.warning("api_key.scheduled_rotation_compensation_skipped", extra=extra)
        return
    _log.warning("api_key.scheduled_rotation_delivery_failed", extra=extra)


async def _finalize_delivered_rotation(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    org_id: uuid.UUID,
    replacement_id: uuid.UUID,
    moment: datetime,
    interval_days: int,
) -> None:
    """Commit the replacement's next due time after its secret was delivered."""
    async with session_factory() as session, session.begin():
        replacement = await session.get(OrgApiKey, replacement_id)
        if replacement is None or replacement.organisation_id != org_id or replacement.revoked_at is not None:
            raise RuntimeError("rotated replacement key disappeared before delivery was finalized")
        replacement.rotation_due_at = moment + timedelta(days=interval_days)
        await session.flush()


async def _attempt_delivery(
    deliver: Callable[[OrgApiKey, str], Awaitable[bool]],
    replacement: OrgApiKey,
    full_key: str,
    *,
    org_id: uuid.UUID,
) -> bool:
    try:
        return bool(await deliver(replacement, full_key))
    except asyncio.CancelledError:
        raise
    except Exception:
        _log.exception(
            "api_key.scheduled_rotation_delivery_error",
            extra={"org_id": str(org_id), "key_id": str(replacement.id)},
        )
        return False


async def _rotate_one_due_key(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    org_id: uuid.UUID,
    key_id: uuid.UUID,
    moment: datetime,
    deliver: Callable[[OrgApiKey, str], Awaitable[bool]],
) -> RotatedKey | None:
    """Commit one key's rotation, then deliver its secret and compensate on failure."""
    try:
        committed = await _commit_rotation_for_key(
            session_factory,
            org_id=org_id,
            key_id=key_id,
            moment=moment,
        )
    except asyncio.CancelledError:
        raise
    except Exception:
        _log.exception(
            "api_key.scheduled_rotation_key_failed",
            extra={"org_id": str(org_id), "key_id": str(key_id)},
        )
        return None
    if committed is None:
        return None
    old_key_id, replacement, full_key, interval_days = committed
    replacement_id = replacement.id
    # Cancellation propagates from _attempt_delivery without compensation: the
    # send may be running in a non-cancellable thread (smtplib via
    # asyncio.to_thread) and still deliver, so compensating could delete a
    # secret the recipient just received. The replacement stays committed and
    # due (pending_delivery) for the next sweep to rotate and re-send.
    delivered = await _attempt_delivery(deliver, replacement, full_key, org_id=org_id)
    if not delivered:
        await _compensate_failed_delivery(
            session_factory,
            org_id=org_id,
            old_key_id=old_key_id,
            replacement_id=replacement_id,
            moment=moment,
        )
        return None
    try:
        await _finalize_delivered_rotation(
            session_factory,
            org_id=org_id,
            replacement_id=replacement_id,
            moment=moment,
            interval_days=interval_days,
        )
        replacement.rotation_due_at = moment + timedelta(days=interval_days)
    except asyncio.CancelledError:
        raise
    except Exception:
        # The secret was already emailed and the rotation is committed; leave
        # the replacement due so the next sweep rotates it again rather than
        # stranding the owner with an unknown key.
        _log.exception(
            "api_key.scheduled_rotation_finalize_failed",
            extra={"org_id": str(org_id), "old_key_id": str(old_key_id), "new_key_id": str(replacement_id)},
        )
    _log.info(
        "api_key.scheduled_rotation",
        extra={
            "org_id": str(org_id),
            "old_key_id": str(old_key_id),
            "new_key_id": str(replacement_id),
            "lookup_prefix": _masked_prefix(replacement),
        },
    )
    return RotatedKey(
        old_key_id=old_key_id,
        key=replacement,
        full_key=full_key,
        interval_days=interval_days,
    )


async def _sweep_scheduled_rotation(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    org_id: uuid.UUID,
    moment: datetime,
    deliver: Callable[[OrgApiKey, str], Awaitable[bool]],
    limit: int,
) -> ScheduledRotationResult:
    async with session_factory() as session, session.begin():
        candidate_ids = list((await session.execute(select(OrgApiKey.id).where(*_rotation_due_filters(org_id=org_id, moment=moment)).order_by(OrgApiKey.created_at.asc(), OrgApiKey.id.asc()).limit(limit))).scalars())
    rotated: list[RotatedKey] = []
    for key_id in candidate_ids:
        rotated_key = await _rotate_one_due_key(
            session_factory,
            org_id=org_id,
            key_id=key_id,
            moment=moment,
            deliver=deliver,
        )
        if rotated_key is not None:
            rotated.append(rotated_key)
    return ScheduledRotationResult(rotated=tuple(rotated))


def _make_email_delivery(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    org_id: uuid.UUID,
) -> Callable[[OrgApiKey, str], Awaitable[bool]]:
    """Build the default delivery callback: email the secret after the commit."""

    async def _deliver(replacement: OrgApiKey, full_key: str) -> bool:
        from farna.settings import get_settings

        replacement_id = replacement.id
        settings = get_settings()
        async with session_factory() as session, session.begin():
            current = await session.get(OrgApiKey, replacement_id)
            if current is None or current.organisation_id != org_id:
                return False
            if not getattr(settings, "smtp_host", ""):
                _log.warning(
                    "api_key.rotation_delivery_disabled_no_smtp",
                    extra={"org_id": str(org_id), "key_id": str(replacement_id)},
                )
                return False
            recipients = await _rotation_recipients(session, org_id=org_id, key=current)
            if not recipients:
                _log.warning(
                    "api_key.rotation_delivery_no_recipients",
                    extra={"org_id": str(org_id), "key_id": str(replacement_id)},
                )
                return False
        # The read transaction is closed (the rotation itself was committed
        # before delivery began); a commit failure here cannot turn an
        # already-accepted email into a false delivery failure.
        return await deliver_rotated_key_email(
            session,
            org_id=org_id,
            key=replacement,
            full_key=full_key,
            settings=settings,
            recipients=recipients,
        )

    return _deliver


async def run_key_lifecycle_sweep(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    org_id: uuid.UUID,
    now: datetime | None = None,
    deliver: Callable[[OrgApiKey, str], Awaitable[bool]] | None = None,
    limit: int = 100,
) -> KeyLifecycleRunResult:
    """Transaction-owning lifecycle sweep for one organisation (system cron path).

    Runs the three lifecycle actions in separate committed transactions so an
    external side effect can never be undone by a later failure:

    1. reconcile orphaned keys (revoke with ``account_decommissioned``);
    2. rotate due keys one per committed transaction, then deliver each
       replacement secret (email by default) and compensate on a failed
       delivery by restoring the old key and dropping the undelivered
       replacement;
    3. emit expiry notices.

    A later key failure, notice failure or audit failure cannot roll back a
    rotation whose email was already sent. Rotation/notice stage failures
    after an earlier committed stage are logged and recorded in
    ``failed_stages`` so the completed actions are still counted and audited.
    *deliver* is injectable for tests; the default sends the one-time secret
    via :func:`deliver_rotated_key_email` only after the rotation transaction
    has committed (and after its recipient read transaction closed).
    """
    moment = now or datetime.now(UTC)
    async with session_factory() as session, session.begin():
        reconciliation = await reconcile_orphaned_keys(session, org_id=org_id, now=moment)
    failed_stages: list[str] = []
    delivery = deliver if deliver is not None else _make_email_delivery(session_factory, org_id=org_id)
    rotation: ScheduledRotationResult
    try:
        rotation = await _sweep_scheduled_rotation(
            session_factory,
            org_id=org_id,
            moment=moment,
            deliver=delivery,
            limit=limit,
        )
    except asyncio.CancelledError:
        raise
    except Exception:
        _log.exception("api_key.scheduled_rotation_sweep_failed", extra={"org_id": str(org_id)})
        failed_stages.append("rotation")
        rotation = ScheduledRotationResult(rotated=())
    notices: ExpiryNoticeResult
    try:
        async with session_factory() as session, session.begin():
            notices = await send_expiry_notices(session, org_id=org_id, now=moment)
    except asyncio.CancelledError:
        raise
    except Exception:
        _log.exception("api_key.expiry_notices_failed", extra={"org_id": str(org_id)})
        failed_stages.append("expiry_notices")
        notices = ExpiryNoticeResult(notices=())
    return KeyLifecycleRunResult(
        organisation_id=org_id,
        orphan_reconciliation=reconciliation,
        rotation=rotation,
        expiry_notices=notices,
        failed_stages=tuple(failed_stages),
    )


def _identity_state(account: Account | None, membership: OrgMembership | None, *, now: datetime) -> str:
    """Classify an owner against active-identity semantics (derived fact)."""
    if account is None:
        return _IDENTITY_STATE_MISSING_ACCOUNT
    if membership is None:
        return _IDENTITY_STATE_MISSING_MEMBERSHIP
    if account.decommissioned_at is not None:
        return _IDENTITY_STATE_ACCOUNT_DECOMMISSIONED
    if account.active is not True:
        return _IDENTITY_STATE_ACCOUNT_INACTIVE
    if is_break_glass_denied(
        is_break_glass=bool(account.is_break_glass),
        break_glass_expires_at=_as_utc(account.break_glass_expires_at),
        break_glass_deactivated_at=_as_utc(account.break_glass_deactivated_at),
        active=bool(account.active),
        now=now,
    ):
        return _IDENTITY_STATE_BREAK_GLASS_DENIED
    if membership.deactivated_at is not None:
        return _IDENTITY_STATE_MEMBERSHIP_DEACTIVATED
    return _IDENTITY_STATE_ACTIVE


def _observed_timestamp(field: str, value: datetime | None, *, missing_reason: str) -> ProvenanceRecord:
    """Record an emitted timestamp field as observed, or unavailable when absent."""
    if value is None:
        return ProvenanceRecord(
            field=field,
            provenance_class=ProvenanceClass.UNAVAILABLE,
            reason=missing_reason,
        )
    normalised = _as_utc(value)
    return ProvenanceRecord(
        field=field,
        provenance_class=ProvenanceClass.OBSERVED,
        value=normalised.isoformat() if normalised is not None else None,
    )


def _entry_provenance(
    key: OrgApiKey,
    account: Account | None,
    state: str,
) -> tuple[ProvenanceRecord, ...]:
    """Per-field provenance keyed by the emitted entry field name.

    Every field in ``OrphanedKeyEntry.to_dict()`` (other than
    ``field_provenance`` itself) has exactly one record: directly read key
    facts are observed, masked/derived facts carry a named method, and facts
    that cannot be read are unavailable with a reason.
    """
    records: list[ProvenanceRecord] = [
        ProvenanceRecord(field="key_id", provenance_class=ProvenanceClass.OBSERVED, value=str(key.id)),
        ProvenanceRecord(field="name", provenance_class=ProvenanceClass.OBSERVED, value=key.name),
        ProvenanceRecord(field="role", provenance_class=ProvenanceClass.OBSERVED, value=key.role),
        ProvenanceRecord(field="scope", provenance_class=ProvenanceClass.OBSERVED, value=_scope_for_key(key)),
        ProvenanceRecord(
            field="lookup_prefix",
            provenance_class=ProvenanceClass.DERIVED,
            value=_masked_prefix(key),
            method="mask_api_key_lookup_prefix",
        ),
        ProvenanceRecord(
            field="owner_account_id",
            provenance_class=ProvenanceClass.OBSERVED,
            value=str(key.account_id),
        ),
        ProvenanceRecord(
            field="identity_state",
            provenance_class=ProvenanceClass.DERIVED,
            value=state,
            method="reconcile_key_owner_against_account_and_org_membership",
        ),
    ]
    if account is None:
        missing_reason = "Owner account row is missing for this key."
        records.append(
            ProvenanceRecord(
                field="owner_display_name",
                provenance_class=ProvenanceClass.UNAVAILABLE,
                reason=missing_reason,
            )
        )
        records.append(
            ProvenanceRecord(
                field="owner_kind",
                provenance_class=ProvenanceClass.UNAVAILABLE,
                reason=missing_reason,
            )
        )
    else:
        records.append(
            ProvenanceRecord(
                field="owner_display_name",
                provenance_class=ProvenanceClass.OBSERVED,
                value=account.display_name,
            )
        )
        records.append(
            ProvenanceRecord(
                field="owner_kind",
                provenance_class=ProvenanceClass.OBSERVED,
                value=account.kind,
            )
        )
    records.append(
        _observed_timestamp(
            "expires_at",
            key.expires_at,
            missing_reason="Key has no expiry timestamp.",
        )
    )
    records.append(
        _observed_timestamp(
            "last_used_at",
            key.last_used_at,
            missing_reason="Key has not been used.",
        )
    )
    return tuple(records)


async def build_orphaned_key_report(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    now: datetime | None = None,
) -> OrphanedKeyReport:
    """Reconcile active key owners against the org's active identities.

    Read-only. Every user-managed (non-run) unrevoked key is evaluated: a key
    owned by an active identity in this organisation is reconciled (and never
    appears in ``orphaned_keys``); a key whose owner account is missing,
    inactive, decommissioned, break-glass-denied or has a missing/deactivated
    membership is reported as orphaned with per-field provenance. No secret
    material (raw key or hash) is read into or returned by the report.
    """
    moment = now or datetime.now(UTC)
    key_rows = list(
        (
            await session.execute(
                select(OrgApiKey, Account, OrgMembership)
                .options(defer(OrgApiKey.hashed_secret))
                .outerjoin(Account, Account.id == OrgApiKey.account_id)
                .outerjoin(
                    OrgMembership,
                    and_(
                        OrgMembership.account_id == OrgApiKey.account_id,
                        OrgMembership.organisation_id == OrgApiKey.organisation_id,
                    ),
                )
                .where(
                    OrgApiKey.organisation_id == org_id,
                    OrgApiKey.revoked_at.is_(None),
                    OrgApiKey.run_id.is_(None),
                    ~OrgApiKey.name.like(_RUN_API_KEY_NAME_LIKE),
                )
                .order_by(OrgApiKey.created_at.asc(), OrgApiKey.id.asc())
            )
        ).all()
    )
    active_identities = int(
        (
            await session.execute(
                select(func.count())
                .select_from(OrgMembership)
                .join(Account, Account.id == OrgMembership.account_id)
                .where(
                    OrgMembership.organisation_id == org_id,
                    OrgMembership.deactivated_at.is_(None),
                    Account.active.is_(True),
                    Account.decommissioned_at.is_(None),
                    ~denied_predicate(now=literal(moment)),
                )
            )
        ).scalar_one()
    )
    orphaned: list[OrphanedKeyEntry] = []
    reconciled_active_keys = 0
    for key, account, membership in key_rows:
        state = _identity_state(account, membership, now=moment)
        if state == _IDENTITY_STATE_ACTIVE:
            reconciled_active_keys += 1
            continue
        orphaned.append(
            OrphanedKeyEntry(
                key_id=key.id,
                name=key.name,
                role=key.role,
                scope=_scope_for_key(key),
                lookup_prefix_masked=_masked_prefix(key),
                owner_account_id=key.account_id,
                owner_display_name=account.display_name if account is not None else None,
                owner_kind=account.kind if account is not None else None,
                identity_state=state,
                expires_at=_as_utc(key.expires_at),
                last_used_at=_as_utc(key.last_used_at),
                field_provenance=_entry_provenance(key, account, state),
            )
        )
    report_provenance = (
        ProvenanceRecord(
            field="organisation_id",
            provenance_class=ProvenanceClass.OBSERVED,
            value=str(org_id),
        ),
        ProvenanceRecord(
            field="generated_at",
            provenance_class=ProvenanceClass.OBSERVED,
            value=moment.isoformat(),
        ),
        ProvenanceRecord(
            field="keys_evaluated",
            provenance_class=ProvenanceClass.OBSERVED,
            value=len(key_rows),
        ),
        ProvenanceRecord(
            field="active_identities",
            provenance_class=ProvenanceClass.OBSERVED,
            value=active_identities,
        ),
        ProvenanceRecord(
            field="orphaned_keys",
            provenance_class=ProvenanceClass.DERIVED,
            value=len(orphaned),
            method="reconcile_key_owners_against_active_identities",
        ),
        ProvenanceRecord(
            field="reconciled_active_keys",
            provenance_class=ProvenanceClass.DERIVED,
            value=reconciled_active_keys,
            method="reconcile_key_owners_against_active_identities",
        ),
    )
    return OrphanedKeyReport(
        organisation_id=org_id,
        generated_at=moment,
        keys_evaluated=len(key_rows),
        active_identities=active_identities,
        reconciled_active_keys=reconciled_active_keys,
        orphaned_keys=tuple(orphaned),
        provenance=report_provenance,
    )


async def reconcile_orphaned_keys(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    now: datetime | None = None,
) -> OrphanReconciliationResult:
    """Report orphaned keys and revoke them with ``account_decommissioned``.

    The returned report describes the state BEFORE revocation (so the caller
    sees which keys were reconciled); ``revoked_key_ids``/``revoked_count``
    record the mutation.
    """
    moment = now or datetime.now(UTC)
    report = await build_orphaned_key_report(session, org_id=org_id, now=moment)
    orphan_ids = tuple(entry.key_id for entry in report.orphaned_keys)
    if not orphan_ids:
        return OrphanReconciliationResult(report=report, revoked_key_ids=(), revoked_count=0)
    result = await session.execute(
        update(OrgApiKey)
        .where(
            OrgApiKey.organisation_id == org_id,
            OrgApiKey.id.in_(orphan_ids),
            OrgApiKey.revoked_at.is_(None),
        )
        .values(revoked_at=moment, revocation_reason=REVOCATION_REASON_ACCOUNT_DECOMMISSIONED)
        .returning(OrgApiKey.id)
    )
    revoked_ids = tuple(result.scalars().all())
    revoked = len(revoked_ids)
    await session.flush()
    if revoked:
        _log.info(
            "api_key.orphaned_keys_reconciled",
            extra={"org_id": str(org_id), "orphaned_keys": len(orphan_ids), "revoked": revoked},
        )
    return OrphanReconciliationResult(report=report, revoked_key_ids=revoked_ids, revoked_count=revoked)


async def send_expiry_notices(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    now: datetime | None = None,
    window_days: int = EXPIRY_NOTICE_WINDOW_DAYS,
    limit: int = 100,
) -> ExpiryNoticeResult:
    """Emit one in-app expiry notice per active key entering the notice window.

    A live human owner with a live membership gets a user-scoped notice; a
    service-owned or otherwise non-human/inactive owner routes the notice to
    org admins so a machine key's expiry is visible to an operator. Every
    notice is metadata-only (key name, masked prefix, expiry date — never the
    secret) and ``expiry_notice_sent_at`` prevents duplicate notices until the
    key's expiry is extended.
    """
    if window_days < 1:
        raise ApiKeyLifecyclePolicyError("window_days must be a positive number of days")
    moment = now or datetime.now(UTC)
    window_end = moment + timedelta(days=window_days)
    stmt = (
        select(OrgApiKey, Account, OrgMembership)
        .options(defer(OrgApiKey.hashed_secret))
        .outerjoin(Account, Account.id == OrgApiKey.account_id)
        .outerjoin(
            OrgMembership,
            and_(
                OrgMembership.account_id == OrgApiKey.account_id,
                OrgMembership.organisation_id == OrgApiKey.organisation_id,
            ),
        )
        .where(
            OrgApiKey.organisation_id == org_id,
            OrgApiKey.revoked_at.is_(None),
            OrgApiKey.run_id.is_(None),
            ~OrgApiKey.name.like(_RUN_API_KEY_NAME_LIKE),
            OrgApiKey.expiry_notice_sent_at.is_(None),
            OrgApiKey.expires_at.is_not(None),
            OrgApiKey.expires_at > moment,
            OrgApiKey.expires_at <= window_end,
        )
        .order_by(OrgApiKey.expires_at.asc(), OrgApiKey.id.asc())
        .limit(limit)
    )
    rows = list((await session.execute(stmt)).all())
    notices: list[ExpiryNotice] = []
    for key, account, membership in rows:
        human_owner = _is_live_human_owner(account, membership, now=moment)
        target_user_id = account.id if human_owner and account is not None else None
        scope = "user" if target_user_id is not None else "admin"
        expires_at = _as_utc(key.expires_at) or window_end
        title = f"API key expiring soon — {key.name}"
        body = f'API key "{key.name}" ({_masked_prefix(key)}) expires on {expires_at.date().isoformat()}. Rotate it or create its replacement before it stops working.'
        await create_notification(
            session,
            org_id=org_id,
            scope=scope,
            level="warning",
            category=EXPIRY_NOTICE_CATEGORY,
            title=title,
            body=body,
            action_url=_API_KEY_SETTINGS_PATH,
            dismiss_strategy="user_only" if scope == "user" else "org_admin",
            dismissible_at_scope=True,
            target_user_id=target_user_id,
            expires_at=moment + timedelta(days=EXPIRY_NOTICE_TTL_DAYS),
        )
        key.expiry_notice_sent_at = moment
        notices.append(
            ExpiryNotice(
                key_id=key.id,
                owner_account_id=key.account_id,
                scope=scope,
                target_user_id=target_user_id,
                expires_at=expires_at,
            )
        )
    if notices:
        await session.flush()
        _log.info(
            "api_key.expiry_notices_sent",
            extra={"org_id": str(org_id), "notices": len(notices)},
        )
    return ExpiryNoticeResult(notices=tuple(notices))
