"""Database reads and writes behind a release sign-off and its stored pack.

Every query filters on ``organisation_id`` explicitly; RLS is the second layer.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from typing import Any, cast

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from farna.core.audit_logger import append_audit_event
from farna.core.evidence_redaction import REDACTED_SENTINEL
from farna.core.release_evidence.model import IDENTITY_ASSURANCE
from farna.core.release_evidence.range import ReleaseRange
from farna.core.release_evidence.signoff import ResolvedMember, SignoffDecision
from farna.credential_redaction import scrub_credentials
from farna.db.models.account import Account
from farna.db.models.org_membership import OrgMembership
from farna.db.models.release_evidence import ReleaseEvidenceRecord

__all__ = [
    "AUDIT_PACK_SIGNED",
    "AUDIT_SIGNOFF_REFUSED",
    "OUTCOME_REFUSED",
    "OUTCOME_SIGNED",
    "load_signoff_history",
    "normalise_ref",
    "record_decision",
    "resolve_members",
]

OUTCOME_SIGNED = "signed"
OUTCOME_REFUSED = "refused"
AUDIT_PACK_SIGNED = "release_evidence.pack_signed"
AUDIT_SIGNOFF_REFUSED = "release_evidence.signoff_refused"

#: How many past decisions are searched for ones overlapping a release range.
_HISTORY_SCAN_LIMIT = 500


def _scrub(value: Any) -> Any:
    return scrub_credentials(value, sentinel=REDACTED_SENTINEL, scrub_keys=False)[0]


def normalise_ref(ref: str) -> str:
    """The stored form of a release ref: credentials scrubbed, truncated to the column width."""
    return cast("str", _scrub(ref)[:255])


def _scim_values(entries: object) -> set[str]:
    if not isinstance(entries, list):
        return set()
    return {entry["value"].strip().lower() for entry in entries if isinstance(entry, dict) and isinstance(entry.get("value"), str)}


async def resolve_members(session: AsyncSession, *, org_id: uuid.UUID, emails: Sequence[str]) -> tuple[ResolvedMember, ...]:
    """The active human members of *org_id* whose account email is one of *emails*."""
    wanted = sorted({email.strip().lower() for email in emails if email.strip()})
    if not wanted:
        return ()
    stmt = (
        select(Account.id, Account.email, Account.display_name, OrgMembership.scim_emails)
        .join(OrgMembership, OrgMembership.account_id == Account.id)
        .where(
            OrgMembership.organisation_id == org_id,
            OrgMembership.deactivated_at.is_(None),
            OrgMembership.scim_deleted_at.is_(None),
            Account.active.is_(True),
            Account.kind == "human",
            func.lower(Account.email).in_(wanted),
        )
    )
    return tuple(
        ResolvedMember(
            account_id=account_id,
            email=email,
            display_name=display_name,
            known_emails=frozenset({email.lower()} | _scim_values(scim_emails)),
        )
        for account_id, email, display_name, scim_emails in (await session.execute(stmt)).all()
    )


async def load_signoff_history(session: AsyncSession, *, org_id: uuid.UUID, range_: ReleaseRange) -> tuple[list[dict[str, Any]], bool]:
    """Past decisions whose commits overlap *range_*, oldest first, and whether the scan was capped."""
    record = ReleaseEvidenceRecord
    stmt = (
        select(
            record.created_at,
            record.from_ref,
            record.to_ref,
            record.outcome,
            record.reason_code,
            record.detail,
            record.policy,
            record.signer_identity,
            record.signer_email,
            record.second_approver_identity,
            record.commit_shas,
        )
        .where(record.organisation_id == org_id)
        .order_by(record.created_at.desc())
        .limit(_HISTORY_SCAN_LIMIT + 1)
    )
    rows = (await session.execute(stmt)).all()
    shas = {commit.sha for commit in range_.commits}
    history = [
        {
            "recorded_at": row.created_at.isoformat(),
            "from_ref": row.from_ref,
            "to_ref": row.to_ref,
            "outcome": row.outcome,
            "reason_code": row.reason_code,
            "detail": row.detail,
            "policy": row.policy,
            "signer_identity": row.signer_identity,
            "signer_email": row.signer_email,
            "second_approver_identity": row.second_approver_identity,
        }
        for row in reversed(rows[:_HISTORY_SCAN_LIMIT])
        if shas.intersection(row.commit_shas)
    ]
    return history, len(rows) > _HISTORY_SCAN_LIMIT


async def record_decision(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    range_: ReleaseRange,
    decision: SignoffDecision,
    tickets: Sequence[str],
    run_count: int = 0,
    pack: bytes | None = None,
) -> uuid.UUID:
    """Persist one sign-off decision (with its pack when signed) and audit it."""
    signed = pack is not None
    signoff = decision.signoff
    second = signoff.second_approver or {}
    second_emails = second.get("emails") or []
    record = ReleaseEvidenceRecord(
        id=uuid.uuid4(),
        organisation_id=org_id,
        from_ref=normalise_ref(range_.from_ref),
        to_ref=normalise_ref(range_.to_ref),
        head_sha=range_.commits[0].sha[:64],
        outcome=OUTCOME_SIGNED if signed else OUTCOME_REFUSED,
        reason_code=decision.reason_code,
        detail=_scrub(decision.detail),
        policy=signoff.policy,
        signer_identity=_scrub(signoff.signer_identity)[:255],
        signer_email=_scrub(", ".join(signoff.signer_emails)) or None,
        second_approver_identity=_scrub(second["identity"])[:255] if second else None,
        second_approver_email=_scrub(", ".join(second_emails)) or None,
        commit_shas=[commit.sha for commit in range_.commits],
        tickets=list(tickets),
        run_count=run_count,
        pack_size=len(pack) if pack is not None else None,
        pack_zip=pack,
    )
    session.add(record)
    await session.flush()
    await append_audit_event(
        session,
        org_id=org_id,
        event_type=AUDIT_PACK_SIGNED if signed else AUDIT_SIGNOFF_REFUSED,
        actor_user_id=decision.signer_account_id,
        resource_type="release_evidence",
        resource_id=record.id,
        payload_json={
            "from_ref": record.from_ref,
            "to_ref": record.to_ref,
            "head_sha": record.head_sha,
            "policy": record.policy,
            "reason_code": record.reason_code,
            "signer_identity": record.signer_identity,
            "second_approver_identity": record.second_approver_identity,
            "identity_assurance": IDENTITY_ASSURANCE,
        },
    )
    return record.id
