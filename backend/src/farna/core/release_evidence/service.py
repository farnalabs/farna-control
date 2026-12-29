"""Build one release pack in one transaction: decide, collect, sign, persist."""

from __future__ import annotations

import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass

from sqlalchemy.ext.asyncio import AsyncSession

from farna.core.release_evidence.build import build_release_evidence
from farna.core.release_evidence.collect import collect_release_records
from farna.core.release_evidence.model import EvidenceGap
from farna.core.release_evidence.pack import build_release_pack
from farna.core.release_evidence.range import ReleaseRange, parse_far_ids
from farna.core.release_evidence.records import load_signoff_history, record_decision, resolve_members
from farna.core.release_evidence.signoff import Approver, SignoffDecision, evaluate_signoff

__all__ = ["ReleaseBuildRequest", "ReleaseBuildResult", "build_and_record_release"]


@dataclass(frozen=True)
class ReleaseBuildRequest:
    """What the operator asked for. ``policy`` comes from server configuration."""

    org_id: uuid.UUID
    range_: ReleaseRange
    policy: str
    signer: Approver
    second: Approver | None
    created_at: str
    exporter_identity: str
    declared_tickets: tuple[str, ...] = ()
    run_ids: tuple[uuid.UUID, ...] = ()


@dataclass(frozen=True)
class ReleaseBuildResult:
    """The recorded decision, plus the pack when the sign-off was accepted."""

    record_id: uuid.UUID
    decision: SignoffDecision
    pack: bytes | None = None
    ticket_count: int = 0
    run_count: int = 0
    skipped_count: int = 0
    waiver_count: int = 0


async def _resolved(session: AsyncSession, org_id: uuid.UUID, approver: Approver) -> Approver:
    members = await resolve_members(session, org_id=org_id, emails=approver.emails)
    return Approver(identity=approver.identity, emails=approver.emails, members=members)


def _normalise_declared_tickets(declared: Sequence[str]) -> tuple[str, ...]:
    """Validate and canonicalise operator-declared ticket ids.

    ``declared_tickets`` can arrive from any caller, not only the CLI, so this
    fails fast with a clear error before any database work rather than letting a
    non-``FAR-<n>`` value raise ``ValueError`` from the sort key mid-transaction.
    """
    tickets: list[str] = []
    for value in declared:
        found = parse_far_ids(value)
        if len(found) != 1 or found[0].lower() != value.strip().lower():
            raise ValueError(f"declared ticket is not a ticket id: {value!r}")
        tickets.extend(found)
    return tuple(tickets)


def _tickets(range_: ReleaseRange, declared: Sequence[str]) -> list[str]:
    return sorted({*range_.tickets(), *declared}, key=lambda ticket: int(ticket.split("-")[1]))


async def build_and_record_release(session: AsyncSession, request: ReleaseBuildRequest, *, signing_key: Callable[[], str]) -> ReleaseBuildResult:
    """Evaluate the sign-off and either record the refusal or sign and store the pack.

    The caller owns the transaction and its RLS grant. A refusal is RETURNED, not
    raised, so the caller's commit keeps the record of it. ``signing_key`` is
    only resolved for an accepted sign-off.
    """
    declared_tickets = _normalise_declared_tickets(request.declared_tickets)
    signer = await _resolved(session, request.org_id, request.signer)
    second = await _resolved(session, request.org_id, request.second) if request.second is not None else None
    decision = evaluate_signoff(policy=request.policy, range_=request.range_, signer=signer, second=second, signed_at=request.created_at)
    tickets = _tickets(request.range_, declared_tickets)
    if not decision.accepted:
        record_id = await record_decision(session, org_id=request.org_id, range_=request.range_, decision=decision, tickets=tickets)
        return ReleaseBuildResult(record_id=record_id, decision=decision)

    records = await collect_release_records(session, org_id=request.org_id, tickets=tickets, explicit_run_ids=request.run_ids)
    history, capped = await load_signoff_history(session, org_id=request.org_id, range_=request.range_)
    gaps = list(records.gaps)
    if capped:
        gaps.append(EvidenceGap("signoff_history", "only the most recent sign-off decisions were searched for this range; older ones are not listed."))
    key = signing_key()
    envelope = build_release_evidence(
        organisation_id=str(request.org_id),
        exporter_identity=request.exporter_identity,
        created_at=request.created_at,
        range_=request.range_,
        runs=records.runs,
        check_outcomes=records.check_outcomes,
        skipped_checks=records.skipped_checks,
        waivers=records.waivers,
        gaps=gaps,
        signoff=decision.signoff,
        private_key_pem=key,
        signoff_history=history,
        declared_tickets=declared_tickets,
    )
    pack = build_release_pack(envelope, records.run_records, private_key_pem=key)
    record_id = await record_decision(
        session,
        org_id=request.org_id,
        range_=request.range_,
        decision=decision,
        tickets=tickets,
        run_count=len(records.runs),
        pack=pack,
    )
    return ReleaseBuildResult(
        record_id=record_id,
        decision=decision,
        pack=pack,
        ticket_count=len(tickets),
        run_count=len(records.runs),
        skipped_count=len(records.skipped_checks),
        waiver_count=len(records.waivers),
    )
