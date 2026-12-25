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
cron. No function here persists or logs a raw API key value; the only raw
secret is the one-time ``RotatedKey.full_key`` returned to the caller.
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
from sqlalchemy.ext.asyncio import AsyncSession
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
from farna.db.models.account import KIND_HUMAN, Account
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


class _RotationDeliveryError(Exception):
    """Internal signal that the replacement secret could not be delivered."""


@dataclass(frozen=True)
class RotatedKey:
    """A rotated key and the one-time replacement secret material.

    ``full_key`` is returned to the caller once and is never stored or logged.
    """

    old_key_id: uuid.UUID
    key: OrgApiKey
    full_key: str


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


def _retained_lifetime(key: OrgApiKey, moment: datetime) -> timedelta:
    """Return the replacement key's lifetime, preserving the old key's span.

    Service-owned keys cap at 365 days, so a legacy longer span is clamped to
    that documented ceiling rather than failing the sweep.
    """
    created_at = _as_utc(key.created_at) or moment
    expires_at = _as_utc(key.expires_at)
    lifetime = _DEFAULT_KEY_LIFETIME if expires_at is None or expires_at <= created_at else expires_at - created_at
    ceiling = timedelta(days=SERVICE_KEY_MAX_TTL_DAYS)
    return min(lifetime, ceiling)


def _replacement_grants(key: OrgApiKey) -> frozenset[str] | None:
    raw_grants = getattr(key, "grants", None)
    if not isinstance(raw_grants, str):
        return None
    return parse_grants(raw_grants)


def _scope_for_key(key: OrgApiKey) -> str:
    raw_scope = getattr(key, "scope", None)
    return raw_scope if isinstance(raw_scope, str) and raw_scope else "org"


async def _rotation_recipients(session: AsyncSession, *, org_id: uuid.UUID, key: OrgApiKey) -> list[str]:
    """Return the delivery recipients for a rotated key's one-time secret.

    A live human owner gets the secret at their own account email; otherwise
    (service-owned key, inactive/missing human owner) the organisation's active
    human admins receive it so an operator can hand it to the consumer.
    """
    account = await session.get(Account, key.account_id)
    if account is not None and account.kind == KIND_HUMAN and account.active is True and account.is_break_glass is not True and account.decommissioned_at is None and isinstance(getattr(account, "email", None), str) and account.email:
        membership_id = await session.scalar(
            select(OrgMembership.id).where(
                OrgMembership.account_id == account.id,
                OrgMembership.organisation_id == org_id,
                OrgMembership.deactivated_at.is_(None),
            )
        )
        if membership_id is not None:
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
            Account.is_break_glass.is_(False),
            Account.email.is_not(None),
        )
        .order_by(Account.email.asc())
    )
    return sorted({email for email in rows.scalars().all() if isinstance(email, str) and email})


async def deliver_rotated_key_email(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    key: OrgApiKey,
    full_key: str,
    settings: Any | None = None,
    sender: Callable[..., bool] | None = None,
) -> bool:
    """Deliver a rotated key's one-time secret by email without persisting it.

    Scheduled rotation must not revoke the old key when nobody can receive the
    replacement. This function returns ``False`` when SMTP is unconfigured, no
    deliverable recipient exists, or the send fails — leaving the caller's
    savepoint to roll the rotation back so the old key stays active. The raw
    key appears only in the transient email body; it is never stored, logged,
    or included in the audit summary.
    """
    if settings is None:
        from farna.settings import get_settings

        settings = get_settings()
    if not getattr(settings, "smtp_host", ""):
        _log.warning("api_key.rotation_delivery_disabled_no_smtp", extra={"org_id": str(org_id), "key_id": str(key.id)})
        return False
    recipients = await _rotation_recipients(session, org_id=org_id, key=key)
    if not recipients:
        _log.warning("api_key.rotation_delivery_no_recipients", extra={"org_id": str(org_id), "key_id": str(key.id)})
        return False
    email_sender: Callable[..., bool]
    if sender is not None:
        email_sender = sender
    else:
        from farna.core.email_service import send_email

        email_sender = send_email
    subject = f"Farna Control API key rotated — {key.name}"
    safe_name = html.escape(key.name)
    safe_key = html.escape(full_key)
    body_text = f'API key "{key.name}" was rotated. The previous key has been revoked.\n\nNew API key (shown once): {full_key}\n\nStore it now; it is not persisted and cannot be shown again.'
    body_html = f"<p>API key &quot;{safe_name}&quot; was rotated. The previous key has been revoked.</p><p>New API key (shown once): <code>{safe_key}</code></p><p>Store it now; it is not persisted and cannot be shown again.</p>"
    try:
        delivered = await asyncio.to_thread(email_sender, settings, recipients, subject, body_html, body_text)
    except asyncio.CancelledError:
        raise
    except Exception:
        _log.exception("api_key.rotation_delivery_failed", extra={"org_id": str(org_id), "key_id": str(key.id)})
        return False
    if not delivered:
        _log.warning("api_key.rotation_delivery_rejected", extra={"org_id": str(org_id), "key_id": str(key.id)})
    return bool(delivered)


async def run_scheduled_rotation(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    now: datetime | None = None,
    limit: int = 100,
    deliver: Callable[[OrgApiKey, str], Awaitable[bool]] | None = None,
) -> ScheduledRotationResult:
    """Rotate every active, unexpired key whose scheduled rotation is due.

    The replacement keeps the old key's owner, name, role, scope, team and
    grant set, receives a fresh lifetime, and inherits the same rotation
    interval. The old key is revoked in the same transaction with
    ``key_rotation`` so the replacement is immediate and the old secret stops
    validating at once. An already-expired key is never rotated (rotation must
    not revive an expired credential). ``full_key`` is returned once to the
    caller and is never written to the database or logs.

    When *deliver* is supplied, the replacement is created and the old key
    revoked inside a per-key SAVEPOINT, then *deliver* must accept the one-time
    secret. A refused/failed delivery rolls that key's savepoint back and the
    old key stays active — a scheduled rotation never destroys a credential
    nobody received.
    """
    moment = now or datetime.now(UTC)
    stmt = (
        select(OrgApiKey)
        .where(
            OrgApiKey.organisation_id == org_id,
            OrgApiKey.revoked_at.is_(None),
            OrgApiKey.run_id.is_(None),
            OrgApiKey.expires_at > moment,
            ~OrgApiKey.name.like(_RUN_API_KEY_NAME_LIKE),
            OrgApiKey.rotation_interval_days.is_not(None),
            OrgApiKey.rotation_interval_days > 0,
            or_(OrgApiKey.rotation_due_at.is_(None), OrgApiKey.rotation_due_at <= moment),
        )
        .order_by(OrgApiKey.created_at.asc(), OrgApiKey.id.asc())
        .limit(limit)
    )
    keys = list((await session.execute(stmt)).scalars().all())
    rotated: list[RotatedKey] = []
    for key in keys:
        key_id = key.id
        interval_days = key.rotation_interval_days
        if not isinstance(interval_days, int) or interval_days < 1:
            # Defensive: the DB CHECK refuses this, but a malformed row in a
            # test-only backend must never loop or divide by zero.
            continue
        due_at = _as_utc(key.rotation_due_at)
        if due_at is None:
            created_at = _as_utc(key.created_at)
            due_at = created_at + timedelta(days=interval_days) if created_at is not None else None
        if due_at is not None and due_at > moment:
            continue
        lifetime = _retained_lifetime(key, moment)
        try:
            async with session.begin_nested():
                replacement, full_key = await create_api_key(
                    session,
                    org_id=org_id,
                    name=key.name,
                    role=key.role,
                    account_id=key.account_id,
                    team_id=key.team_id,
                    expires_at=moment + lifetime,
                    scope=_scope_for_key(key),
                    grants=_replacement_grants(key),
                    rotation_interval_days=interval_days,
                )
                replacement.rotation_due_at = moment + timedelta(days=interval_days)
                key.revoked_at = moment
                key.revocation_reason = REVOCATION_REASON_KEY_ROTATION
                await session.flush()
                if deliver is not None and not await deliver(replacement, full_key):
                    raise _RotationDeliveryError
        except _RotationDeliveryError:
            _log.warning(
                "api_key.scheduled_rotation_delivery_failed",
                extra={"org_id": str(org_id), "key_id": str(key_id)},
            )
            continue
        rotated.append(RotatedKey(old_key_id=key_id, key=replacement, full_key=full_key))
        _log.info(
            "api_key.scheduled_rotation",
            extra={
                "org_id": str(org_id),
                "old_key_id": str(key_id),
                "new_key_id": str(replacement.id),
                "lookup_prefix": _masked_prefix(replacement),
            },
        )
    return ScheduledRotationResult(rotated=tuple(rotated))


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


def _entry_provenance(
    key: OrgApiKey,
    account: Account | None,
    state: str,
) -> tuple[ProvenanceRecord, ...]:
    records: list[ProvenanceRecord] = [
        ProvenanceRecord(field="key.id", provenance_class=ProvenanceClass.OBSERVED, value=str(key.id)),
        ProvenanceRecord(field="key.name", provenance_class=ProvenanceClass.OBSERVED, value=key.name),
        ProvenanceRecord(field="key.role", provenance_class=ProvenanceClass.OBSERVED, value=key.role),
        ProvenanceRecord(field="key.scope", provenance_class=ProvenanceClass.OBSERVED, value=_scope_for_key(key)),
        ProvenanceRecord(
            field="key.lookup_prefix_masked",
            provenance_class=ProvenanceClass.DERIVED,
            value=_masked_prefix(key),
            method="mask_api_key_lookup_prefix",
        ),
        ProvenanceRecord(
            field="key.owner_account_id",
            provenance_class=ProvenanceClass.OBSERVED,
            value=str(key.account_id),
        ),
        ProvenanceRecord(
            field="owner.identity_state",
            provenance_class=ProvenanceClass.DERIVED,
            value=state,
            method="reconcile_key_owner_against_account_and_org_membership",
        ),
    ]
    if account is None:
        records.append(
            ProvenanceRecord(
                field="owner.display_name",
                provenance_class=ProvenanceClass.UNAVAILABLE,
                reason="Owner account row is missing for this key.",
            )
        )
    else:
        records.append(
            ProvenanceRecord(
                field="owner.display_name",
                provenance_class=ProvenanceClass.OBSERVED,
                value=account.display_name,
            )
        )
    last_login = getattr(account, "last_login", None) if account is not None else None
    if last_login is not None:
        records.append(
            ProvenanceRecord(
                field="owner.last_login",
                provenance_class=ProvenanceClass.OBSERVED,
                value=last_login.isoformat(),
            )
        )
    else:
        records.append(
            ProvenanceRecord(
                field="owner.last_login",
                provenance_class=ProvenanceClass.UNAVAILABLE,
                reason=("Owner account row is missing for this key." if account is None else "Owner account has no recorded sign-in."),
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
            field="report.generated_at",
            provenance_class=ProvenanceClass.OBSERVED,
            value=moment.isoformat(),
        ),
        ProvenanceRecord(
            field="report.active_identities",
            provenance_class=ProvenanceClass.OBSERVED,
            value=active_identities,
        ),
        ProvenanceRecord(
            field="report.orphaned_keys",
            provenance_class=ProvenanceClass.DERIVED,
            value=len(orphaned),
            method="reconcile_key_owners_against_active_identities",
        ),
        ProvenanceRecord(
            field="report.reconciled_active_keys",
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
        human_owner = account is not None and account.kind == KIND_HUMAN and account.active is True and membership is not None and membership.deactivated_at is None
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


async def run_key_lifecycle_automation(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    now: datetime | None = None,
    deliver_rotated_keys: bool = False,
) -> KeyLifecycleRunResult:
    """Run the scheduled lifecycle actions for one organisation.

    Order matters: orphaned keys are reconciled first so an inactive owner's
    key is revoked rather than rotated or notified; scheduled rotation then
    processes keys still owned by active identities; expiry notices run last
    over the surviving active keys. When *deliver_rotated_keys* is true (the
    system cron path), each rotated key's one-time secret is emailed to its
    owner/admins and a delivery failure rolls that rotation back rather than
    revoking the old key.
    """
    moment = now or datetime.now(UTC)
    reconciliation = await reconcile_orphaned_keys(session, org_id=org_id, now=moment)
    deliver: Callable[[OrgApiKey, str], Awaitable[bool]] | None = None
    if deliver_rotated_keys:

        async def _deliver(replacement: OrgApiKey, full_key: str) -> bool:
            return await deliver_rotated_key_email(session, org_id=org_id, key=replacement, full_key=full_key)

        deliver = _deliver
    rotation = await run_scheduled_rotation(session, org_id=org_id, now=moment, deliver=deliver)
    notices = await send_expiry_notices(session, org_id=org_id, now=moment)
    return KeyLifecycleRunResult(
        organisation_id=org_id,
        orphan_reconciliation=reconciliation,
        rotation=rotation,
        expiry_notices=notices,
    )
