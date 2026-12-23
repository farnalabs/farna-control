"""Governed ticket-to-PR loop with policy-gated writes and idempotent triggers.

The loop runs against a real run record (created by the tracker event intake
path), uses the bound tracker and source-host ports, records each write's policy
decision through the control-plane policy decision point and enforces it through
the thin enforcement point before executing the write, and records ticket
linkage and pull-request evidence with per-field provenance.

Idempotency is keyed by ``(organisation, ticket_ref, repository)``: the first
delivery durably claims one ``ticket_to_pr_deliveries`` row in its own committed
transaction before any external write and creates one branch and one pull
request; a repeated trigger for the same ticket finds an existing completed row
and records a ``deduplicated`` outcome without performing another external write.

A partial delivery is resumed only under an explicit policy gate. Resume
verifies that the recorded policy decisions exist in the organisation and allow
every write action, then evaluates the supplied gate freshly for the resuming
run before touching any external system; a missing, fabricated or denying
decision refuses the resume. Each external write records a durable intent on the
delivery row before it executes, and the row carries a short-lived write lease so
concurrent triggers cannot both execute a write. When a write's completion
marker was not recorded, the resume looks up the existing branch, pull request or
tracker link before creating anything, so the failed write is reconciled rather
than duplicated.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Any, Literal, cast

from sqlalchemy import CursorResult, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from farna.core.check_engine.evidence_layer import append_evidence, fetch
from farna.core.policy_decision import DECISION_POINT_CONTROL_PLANE
from farna.core.ticket_to_pr.evidence import (
    DEDUPE_OUTCOME_CREATED,
    DEDUPE_OUTCOME_DEDUPLICATED,
    DEDUPE_OUTCOME_EVIDENCE_KEY,
    DEDUPE_OUTCOME_PENDING,
    PULL_REQUEST_EVIDENCE_KEY,
    TICKET_LINKAGE_EVIDENCE_KEY,
    build_dedupe_outcome_evidence,
    build_pull_request_evidence,
    build_ticket_linkage_evidence,
)
from farna.core.ticket_to_pr.policy import (
    TICKET_TO_PR_WRITE_ACTIONS,
    PolicyWriteRefusedError,
    TicketToPrPolicyGate,
    WritePolicyAuthorization,
    ticket_to_pr_policy_bundle,
)
from farna.db.background import background_session
from farna.db.lifecycle_refs import canonicalise_ref_pair
from farna.db.models.policy_decision import PolicyDecisionRecord
from farna.db.models.run import Run
from farna.db.models.ticket_to_pr import (
    DELIVERY_STATUS_COMPLETED,
    DELIVERY_STATUS_PENDING,
    TicketToPrDelivery,
)
from farna.ports.source_host import SourceHostPort
from farna.ports.tracker import TrackerPort

_EVIDENCE_KEYS: frozenset[str] = frozenset(
    {
        TICKET_LINKAGE_EVIDENCE_KEY,
        PULL_REQUEST_EVIDENCE_KEY,
        DEDUPE_OUTCOME_EVIDENCE_KEY,
    },
)

_log = logging.getLogger(__name__)

_UNSAFE_BRANCH_CHARS = re.compile(r"[^a-z0-9._/-]+")

_LEASE_DURATION = timedelta(minutes=15)
_LEASE_RENEW_INTERVAL_SECONDS = 30.0

StepIntent = Literal["branch", "pull_request", "ticket_link"]

_INTENT_COLUMNS: dict[str, str] = {
    "branch": "branch_requested",
    "pull_request": "pull_request_requested",
    "ticket_link": "ticket_link_requested",
}

_REASON_DECISION_INVALID = "recorded_policy_decision_id_invalid"
_REASON_DECISION_MISSING = "recorded_policy_decision_missing"
_REASON_DECISION_UNAUTHORISED = "recorded_policy_decision_does_not_authorise_write"


class TicketToPrError(RuntimeError):
    """Base named fail-closed error for the governed ticket-to-PR loop."""

    error_code: str = "ticket_to_pr.error"

    def __init__(self, message: str, *, error_code: str | None = None) -> None:
        if error_code is not None:
            self.error_code = error_code
        super().__init__(message)


class TicketToPrInputError(TicketToPrError):
    """The governed loop received missing or invalid input."""

    error_code = "ticket_to_pr.invalid_input"


class TicketToPrEvidenceError(TicketToPrError):
    """A write response omitted a required evidence fact."""

    error_code = "ticket_to_pr.evidence_missing"


class TicketToPrIncompleteDeliveryError(TicketToPrError):
    """An existing delivery row is incomplete and must not be duplicated."""

    error_code = "ticket_to_pr.incomplete_delivery"


@dataclass(frozen=True, slots=True)
class TicketToPrOutcome:
    """The observed outcome of one governed ticket-to-PR loop execution."""

    delivery_id: uuid.UUID
    ticket_ref: str
    repository: str
    branch_name: str
    branch_ref: str | None
    pull_request_url: str | None
    pull_request_number: int | None
    deduplicated: bool
    dedupe_outcome: str
    policy_decision_ids: tuple[str, ...]
    ticket_linkage_evidence: Mapping[str, Any]
    pull_request_evidence: Mapping[str, Any]
    dedupe_outcome_evidence: Mapping[str, Any]


def branch_name_for_ticket(ticket_ref: str) -> str:
    """Return the deterministic branch name for a canonical ticket reference."""
    if not isinstance(ticket_ref, str) or not ticket_ref.strip():
        raise TicketToPrInputError(
            "ticket-to-PR branch derivation requires a non-empty ticket reference",
            error_code="ticket_to_pr.ticket_ref_required",
        )
    sanitised = _UNSAFE_BRANCH_CHARS.sub("-", ticket_ref.strip().lower()).strip("-")
    if not sanitised:
        raise TicketToPrInputError(
            f"ticket reference {ticket_ref!r} yields no usable branch name",
            error_code="ticket_to_pr.branch_name_empty",
        )
    segments = sanitised.split("/")
    if ".." in sanitised or "//" in sanitised or any(segment in {"", ".", ".."} for segment in segments):
        raise TicketToPrInputError(
            f"ticket reference {ticket_ref!r} yields an unsafe branch name",
            error_code="ticket_to_pr.branch_name_invalid",
        )
    return f"farna/ticket/{sanitised}"


def _ticket_ref_from_run(run: Run) -> tuple[str, str]:
    raw_refs = run.work_item_refs
    if isinstance(raw_refs, list):
        for entry in raw_refs:
            pair = canonicalise_ref_pair(entry)
            if pair is not None:
                return pair
    raise TicketToPrInputError(
        f"run {run.id} carries no canonical work-item reference for the ticket-to-PR loop",
        error_code="ticket_to_pr.ticket_ref_missing",
    )


def _normalise_repository(repository: str) -> str:
    if not isinstance(repository, str) or not repository.strip():
        raise TicketToPrInputError(
            "ticket-to-PR requires a non-empty repository reference",
            error_code="ticket_to_pr.repository_required",
        )
    return repository.strip()


def _first_text(payload: Mapping[str, Any], keys: tuple[str, ...]) -> str | None:
    for key in keys:
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def _pull_request_number(payload: Mapping[str, Any]) -> int | None:
    value = payload.get("number")
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    return None


def _pull_request_title(ticket_ref: str, ticket: Mapping[str, Any]) -> str:
    title = ticket.get("title")
    if isinstance(title, str) and title.strip():
        return f"{ticket_ref}: {title.strip()}"
    return ticket_ref


def _rowcount(result: Any) -> int:
    return int(cast("CursorResult[Any]", result).rowcount)


async def _load_run(
    session: AsyncSession,
    *,
    organisation_id: uuid.UUID,
    run_id: uuid.UUID,
) -> Run:
    result = await session.execute(
        select(Run).where(Run.id == run_id, Run.organisation_id == organisation_id),
    )
    run = result.scalar_one_or_none()
    if run is None:
        raise TicketToPrInputError(
            f"run {run_id} was not found in organisation {organisation_id}",
            error_code="ticket_to_pr.run_not_found",
        )
    return run


async def _load_delivery(
    session: AsyncSession,
    *,
    organisation_id: uuid.UUID,
    ticket_ref: str,
    repository: str,
) -> TicketToPrDelivery | None:
    result = await session.execute(
        select(TicketToPrDelivery).where(
            TicketToPrDelivery.organisation_id == organisation_id,
            TicketToPrDelivery.ticket_ref == ticket_ref,
            TicketToPrDelivery.repository == repository,
        ),
    )
    return result.scalar_one_or_none()


async def _load_pending_delivery(
    session: AsyncSession,
    *,
    organisation_id: uuid.UUID,
    delivery_id: uuid.UUID,
) -> TicketToPrDelivery:
    delivery = await session.get(TicketToPrDelivery, delivery_id)
    if delivery is None or delivery.organisation_id != organisation_id:
        raise TicketToPrError(
            f"ticket-to-PR delivery {delivery_id} does not exist for organisation {organisation_id}",
            error_code="ticket_to_pr.delivery_not_found",
        )
    if delivery.status != DELIVERY_STATUS_PENDING:
        raise TicketToPrIncompleteDeliveryError(
            f"ticket-to-PR delivery {delivery_id} is {delivery.status!r}, expected pending",
        )
    return delivery


async def _load_leased_pending_delivery(
    session: AsyncSession,
    *,
    organisation_id: uuid.UUID,
    delivery_id: uuid.UUID,
    lease_token: str,
) -> TicketToPrDelivery:
    delivery = await _load_pending_delivery(session, organisation_id=organisation_id, delivery_id=delivery_id)
    if delivery.lease_token != lease_token:
        raise TicketToPrError(
            f"ticket-to-PR delivery {delivery_id} is not leased by this execution",
            error_code="ticket_to_pr.lease_lost",
        )
    return delivery


async def _append_run_evidence(
    session: AsyncSession,
    *,
    run: Run,
    ticket_linkage_evidence: Mapping[str, Any],
    pull_request_evidence: Mapping[str, Any],
    dedupe_outcome_evidence: Mapping[str, Any],
) -> None:
    entries = (
        (TICKET_LINKAGE_EVIDENCE_KEY, dict(ticket_linkage_evidence)),
        (PULL_REQUEST_EVIDENCE_KEY, dict(pull_request_evidence)),
        (DEDUPE_OUTCOME_EVIDENCE_KEY, dict(dedupe_outcome_evidence)),
    )
    for key, value in entries:
        append_evidence(
            session,
            organisation_id=run.organisation_id,
            key=key,
            subject_type="run",
            subject_id=str(run.id),
            value=value,
            producer_type="run",
            owner_team_id=run.owner_team_id,
        )


async def _deduplicated_outcome(
    session: AsyncSession,
    *,
    run: Run,
    existing: TicketToPrDelivery,
    ticket_ref: str,
    repository: str,
) -> TicketToPrOutcome:
    linkage = dict(existing.ticket_linkage_evidence or {})
    pull_request = dict(existing.pull_request_evidence or {})
    outcome = DEDUPE_OUTCOME_PENDING if existing.status == DELIVERY_STATUS_PENDING else DEDUPE_OUTCOME_DEDUPLICATED
    dedupe = build_dedupe_outcome_evidence(
        outcome=outcome,
        ticket_ref=ticket_ref,
        repository=repository,
        branch_name=existing.branch_name,
        delivery_id=str(existing.id),
        first_run_id=str(existing.first_run_id) if existing.first_run_id is not None else None,
        pull_request_url=existing.pull_request_url,
    )
    await _append_run_evidence(
        session,
        run=run,
        ticket_linkage_evidence=linkage,
        pull_request_evidence=pull_request,
        dedupe_outcome_evidence=dedupe,
    )
    await session.flush()
    return TicketToPrOutcome(
        delivery_id=existing.id,
        ticket_ref=ticket_ref,
        repository=repository,
        branch_name=existing.branch_name,
        branch_ref=existing.branch_ref,
        pull_request_url=existing.pull_request_url,
        pull_request_number=existing.pull_request_number,
        deduplicated=True,
        dedupe_outcome=outcome,
        policy_decision_ids=tuple(str(value) for value in existing.policy_decision_ids or ()),
        ticket_linkage_evidence=linkage,
        pull_request_evidence=pull_request,
        dedupe_outcome_evidence=dedupe,
    )


async def _authorize_writes(
    session: AsyncSession,
    *,
    gate: TicketToPrPolicyGate,
    organisation_id: uuid.UUID,
    subject: str,
) -> tuple[WritePolicyAuthorization, ...]:
    return tuple(
        [
            await gate.authorize(
                session,
                organisation_id=organisation_id,
                subject=subject,
                action=action,
            )
            for action in TICKET_TO_PR_WRITE_ACTIONS
        ],
    )


async def _verify_recorded_decisions(
    session: AsyncSession,
    *,
    organisation_id: uuid.UUID,
    subject: str,
    decision_ids: Sequence[Any],
) -> None:
    """Verify recorded decisions exist for this run and allow every write action."""
    if not decision_ids:
        raise PolicyWriteRefusedError(action=TICKET_TO_PR_WRITE_ACTIONS[0], reason=_REASON_DECISION_MISSING)
    parsed: list[uuid.UUID] = []
    for raw in decision_ids:
        try:
            parsed.append(uuid.UUID(str(raw)))
        except ValueError as exc:
            raise PolicyWriteRefusedError(action=TICKET_TO_PR_WRITE_ACTIONS[0], reason=_REASON_DECISION_INVALID) from exc
    bundle = ticket_to_pr_policy_bundle()
    result = await session.execute(
        select(PolicyDecisionRecord).where(
            PolicyDecisionRecord.organisation_id == organisation_id,
            PolicyDecisionRecord.id.in_(parsed),
            PolicyDecisionRecord.decision_point == DECISION_POINT_CONTROL_PLANE,
            PolicyDecisionRecord.subject == subject,
            PolicyDecisionRecord.policy_bundle_id == bundle.bundle_id,
            PolicyDecisionRecord.policy_bundle_version == bundle.version,
            PolicyDecisionRecord.policy_bundle_digest == bundle.digest,
        ),
    )
    rows = list(result.scalars().all())
    known_ids = {str(row.id) for row in rows}
    if any(str(decision_id) not in known_ids for decision_id in parsed):
        raise PolicyWriteRefusedError(action=TICKET_TO_PR_WRITE_ACTIONS[0], reason=_REASON_DECISION_MISSING)
    allowed_actions = {row.action for row in rows if row.outcome == "allow"}
    for action in TICKET_TO_PR_WRITE_ACTIONS:
        if action not in allowed_actions:
            raise PolicyWriteRefusedError(action=action, reason=_REASON_DECISION_UNAUTHORISED)


async def _clear_lease(
    session: AsyncSession,
    *,
    organisation_id: uuid.UUID,
    delivery_id: uuid.UUID,
    lease_token: str,
) -> int:
    result = await session.execute(
        update(TicketToPrDelivery)
        .where(
            TicketToPrDelivery.id == delivery_id,
            TicketToPrDelivery.organisation_id == organisation_id,
            TicketToPrDelivery.lease_token == lease_token,
        )
        .values(lease_token=None, lease_expires_at=None)
        .execution_options(synchronize_session=False),
    )
    return _rowcount(result)


async def _release_lease(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    organisation_id: uuid.UUID,
    delivery_id: uuid.UUID,
    lease_token: str,
) -> None:
    async with background_session(organisation_id, session_factory=session_factory) as session:
        await _clear_lease(session, organisation_id=organisation_id, delivery_id=delivery_id, lease_token=lease_token)


async def _renew_lease(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    organisation_id: uuid.UUID,
    delivery_id: uuid.UUID,
    lease_token: str,
) -> None:
    """Refresh the write lease periodically until the run releases it."""
    while True:
        try:
            await asyncio.sleep(_LEASE_RENEW_INTERVAL_SECONDS)
            async with background_session(organisation_id, session_factory=session_factory) as session:
                result = await session.execute(
                    update(TicketToPrDelivery)
                    .where(
                        TicketToPrDelivery.id == delivery_id,
                        TicketToPrDelivery.organisation_id == organisation_id,
                        TicketToPrDelivery.status == DELIVERY_STATUS_PENDING,
                        TicketToPrDelivery.lease_token == lease_token,
                    )
                    .values(lease_expires_at=datetime.now(UTC) + _LEASE_DURATION)
                    .execution_options(synchronize_session=False),
                )
                if _rowcount(result) != 1:
                    return
        except asyncio.CancelledError:
            raise
        except Exception:
            _log.warning("ticket_to_pr.lease_renewal_failed delivery=%s", delivery_id, exc_info=True)
            continue


async def _try_acquire_lease(
    session: AsyncSession,
    *,
    organisation_id: uuid.UUID,
    delivery_id: uuid.UUID,
    lease_token: str,
    now: datetime,
) -> bool:
    result = await session.execute(
        update(TicketToPrDelivery)
        .where(
            TicketToPrDelivery.id == delivery_id,
            TicketToPrDelivery.organisation_id == organisation_id,
            TicketToPrDelivery.status == DELIVERY_STATUS_PENDING,
            or_(
                TicketToPrDelivery.lease_token.is_(None),
                TicketToPrDelivery.lease_expires_at.is_(None),
                TicketToPrDelivery.lease_expires_at < now,
            ),
        )
        .values(lease_token=lease_token, lease_expires_at=now + _LEASE_DURATION)
        .execution_options(synchronize_session=False),
    )
    return _rowcount(result) == 1


async def _record_step_intent(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    organisation_id: uuid.UUID,
    delivery_id: uuid.UUID,
    lease_token: str,
    step: StepIntent,
) -> None:
    column_name = _INTENT_COLUMNS[step]
    async with background_session(organisation_id, session_factory=session_factory) as session:
        result = await session.execute(
            update(TicketToPrDelivery)
            .where(
                TicketToPrDelivery.id == delivery_id,
                TicketToPrDelivery.organisation_id == organisation_id,
                TicketToPrDelivery.status == DELIVERY_STATUS_PENDING,
                TicketToPrDelivery.lease_token == lease_token,
            )
            .values({column_name: True})
            .execution_options(synchronize_session=False),
        )
        if _rowcount(result) != 1:
            raise TicketToPrError(
                f"ticket-to-PR delivery {delivery_id} lost its write lease before recording the {step} intent",
                error_code="ticket_to_pr.lease_lost",
            )


async def _claim_delivery(
    session: AsyncSession,
    *,
    run: Run,
    ticket_ref: str,
    repository: str,
    base_branch: str,
    branch_name: str,
    decision_ids: tuple[str, ...],
    lease_token: str,
    lease_expires_at: datetime,
) -> tuple[TicketToPrDelivery, bool]:
    delivery = TicketToPrDelivery(
        organisation_id=run.organisation_id,
        ticket_ref=ticket_ref,
        repository=repository,
        base_branch=base_branch,
        status=DELIVERY_STATUS_PENDING,
        branch_name=branch_name,
        first_run_id=run.id,
        policy_decision_ids=list(decision_ids),
        lease_token=lease_token,
        lease_expires_at=lease_expires_at,
    )
    try:
        async with session.begin_nested():
            session.add(delivery)
            await session.flush()
    except IntegrityError as exc:
        existing = await _load_delivery(
            session,
            organisation_id=run.organisation_id,
            ticket_ref=ticket_ref,
            repository=repository,
        )
        if existing is None:
            raise TicketToPrError(
                f"ticket-to-PR delivery claim conflicted for {ticket_ref!r} in {repository!r} without an existing delivery record",
                error_code="ticket_to_pr.claim_conflict",
            ) from exc
        return existing, False
    return delivery, True


async def _mark_branch_created(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    organisation_id: uuid.UUID,
    delivery_id: uuid.UUID,
    lease_token: str,
    branch_ref: str | None,
) -> None:
    async with background_session(organisation_id, session_factory=session_factory) as session:
        delivery = await _load_leased_pending_delivery(
            session,
            organisation_id=organisation_id,
            delivery_id=delivery_id,
            lease_token=lease_token,
        )
        delivery.branch_created = True
        delivery.branch_ref = branch_ref
        await session.flush()


async def _mark_pull_request_created(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    organisation_id: uuid.UUID,
    delivery_id: uuid.UUID,
    lease_token: str,
    pull_request_url: str,
    pull_request_number: int | None,
    pull_request_evidence: Mapping[str, Any],
) -> None:
    async with background_session(organisation_id, session_factory=session_factory) as session:
        delivery = await _load_leased_pending_delivery(
            session,
            organisation_id=organisation_id,
            delivery_id=delivery_id,
            lease_token=lease_token,
        )
        delivery.pull_request_url = pull_request_url
        delivery.pull_request_number = pull_request_number
        delivery.pull_request_evidence = dict(pull_request_evidence)
        await session.flush()


async def _mark_ticket_linked(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    organisation_id: uuid.UUID,
    delivery_id: uuid.UUID,
    lease_token: str,
    ticket_linkage_evidence: Mapping[str, Any],
) -> None:
    async with background_session(organisation_id, session_factory=session_factory) as session:
        delivery = await _load_leased_pending_delivery(
            session,
            organisation_id=organisation_id,
            delivery_id=delivery_id,
            lease_token=lease_token,
        )
        delivery.ticket_linked = True
        delivery.ticket_linkage_evidence = dict(ticket_linkage_evidence)
        await session.flush()


async def _finalise_delivery(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    organisation_id: uuid.UUID,
    run_id: uuid.UUID,
    delivery_id: uuid.UUID,
    lease_token: str,
    ticket_linkage: Mapping[str, Any],
    pull_request_evidence: Mapping[str, Any],
    dedupe: Mapping[str, Any],
    pull_request_url: str,
    pull_request_number: int | None,
    decision_ids: tuple[str, ...],
) -> None:
    async with background_session(organisation_id, session_factory=session_factory) as session:
        run = await _load_run(session, organisation_id=organisation_id, run_id=run_id)
        delivery = await _load_leased_pending_delivery(
            session,
            organisation_id=organisation_id,
            delivery_id=delivery_id,
            lease_token=lease_token,
        )
        delivery.status = DELIVERY_STATUS_COMPLETED
        delivery.pull_request_url = pull_request_url
        delivery.pull_request_number = pull_request_number
        delivery.ticket_linkage_evidence = dict(ticket_linkage)
        delivery.pull_request_evidence = dict(pull_request_evidence)
        delivery.policy_decision_ids = list(decision_ids)
        delivery.completed_at = datetime.now(UTC)
        delivery.lease_token = None
        delivery.lease_expires_at = None
        await _append_run_evidence(
            session,
            run=run,
            ticket_linkage_evidence=ticket_linkage,
            pull_request_evidence=pull_request_evidence,
            dedupe_outcome_evidence=dedupe,
        )
        await session.flush()


@dataclass(frozen=True, slots=True)
class _ClaimState:
    delivery_id: uuid.UUID
    ticket_ref: str
    ticket_kind: str
    branch_name: str
    base_branch: str
    decision_ids: tuple[str, ...]
    lease_token: str
    first_run_id: uuid.UUID | None
    branch_requested: bool = False
    branch_created: bool = False
    branch_ref: str | None = None
    pull_request_requested: bool = False
    pull_request_url: str | None = None
    pull_request_number: int | None = None
    pull_request_evidence: Mapping[str, Any] | None = None
    ticket_link_requested: bool = False
    ticket_linked: bool = False
    ticket_linkage_evidence: Mapping[str, Any] | None = None


async def _claim_fresh(
    session: AsyncSession,
    *,
    run: Run,
    ticket_kind: str,
    ticket_ref: str,
    branch_name: str,
    repository: str,
    base_branch: str,
    gate: TicketToPrPolicyGate,
) -> tuple[TicketToPrOutcome | None, _ClaimState | None, PolicyWriteRefusedError | None]:
    authorizations: tuple[WritePolicyAuthorization, ...] = ()
    try:
        authorizations = await _authorize_writes(
            session,
            gate=gate,
            organisation_id=run.organisation_id,
            subject=f"run:{run.id}",
        )
    except PolicyWriteRefusedError as exc:
        return None, None, exc
    decision_ids = tuple(str(auth.decision_id) for auth in authorizations)
    lease_token = uuid.uuid4().hex
    lease_expires_at = datetime.now(UTC) + _LEASE_DURATION
    delivery, claimed = await _claim_delivery(
        session,
        run=run,
        ticket_ref=ticket_ref,
        repository=repository,
        base_branch=base_branch,
        branch_name=branch_name,
        decision_ids=decision_ids,
        lease_token=lease_token,
        lease_expires_at=lease_expires_at,
    )
    if not claimed:
        return (
            await _deduplicated_outcome(
                session,
                run=run,
                existing=delivery,
                ticket_ref=ticket_ref,
                repository=repository,
            ),
            None,
            None,
        )
    state = _ClaimState(
        delivery_id=delivery.id,
        ticket_ref=ticket_ref,
        ticket_kind=ticket_kind,
        branch_name=branch_name,
        base_branch=base_branch,
        decision_ids=decision_ids,
        lease_token=lease_token,
        first_run_id=run.id,
    )
    return None, state, None


async def _resume_claim(
    session: AsyncSession,
    *,
    existing: TicketToPrDelivery,
    run: Run,
    ticket_kind: str,
    ticket_ref: str,
    gate: TicketToPrPolicyGate,
) -> tuple[TicketToPrOutcome | None, _ClaimState | None, PolicyWriteRefusedError | None]:
    lease_token = uuid.uuid4().hex
    if not await _try_acquire_lease(
        session,
        organisation_id=run.organisation_id,
        delivery_id=existing.id,
        lease_token=lease_token,
        now=datetime.now(UTC),
    ):
        await session.refresh(existing)
        return (
            await _deduplicated_outcome(
                session,
                run=run,
                existing=existing,
                ticket_ref=ticket_ref,
                repository=existing.repository,
            ),
            None,
            None,
        )
    await session.refresh(existing)
    stored_subject = f"run:{existing.first_run_id if existing.first_run_id is not None else run.id}"
    try:
        await _verify_recorded_decisions(
            session,
            organisation_id=run.organisation_id,
            subject=stored_subject,
            decision_ids=existing.policy_decision_ids,
        )
        authorizations = await _authorize_writes(
            session,
            gate=gate,
            organisation_id=run.organisation_id,
            subject=f"run:{run.id}",
        )
    except PolicyWriteRefusedError as exc:
        await _clear_lease(
            session,
            organisation_id=run.organisation_id,
            delivery_id=existing.id,
            lease_token=lease_token,
        )
        return None, None, exc
    decision_ids = tuple(str(auth.decision_id) for auth in authorizations)
    return None, _resume_state(existing, ticket_kind, ticket_ref, lease_token, decision_ids), None


def _resume_state(
    existing: TicketToPrDelivery,
    ticket_kind: str,
    ticket_ref: str,
    lease_token: str,
    decision_ids: tuple[str, ...],
) -> _ClaimState:
    return _ClaimState(
        delivery_id=existing.id,
        ticket_ref=ticket_ref,
        ticket_kind=ticket_kind,
        branch_name=existing.branch_name,
        base_branch=existing.base_branch,
        decision_ids=decision_ids,
        lease_token=lease_token,
        first_run_id=existing.first_run_id,
        branch_requested=existing.branch_requested,
        branch_created=existing.branch_created,
        branch_ref=existing.branch_ref,
        pull_request_requested=existing.pull_request_requested,
        pull_request_url=existing.pull_request_url,
        pull_request_number=existing.pull_request_number,
        pull_request_evidence=dict(existing.pull_request_evidence or {}),
        ticket_link_requested=existing.ticket_link_requested,
        ticket_linked=existing.ticket_linked,
        ticket_linkage_evidence=dict(existing.ticket_linkage_evidence or {}),
    )


async def _claim_or_dedupe(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    organisation_id: uuid.UUID,
    run_id: uuid.UUID,
    repository: str,
    base_branch: str,
    gate: TicketToPrPolicyGate,
    allow_resume: bool,
) -> tuple[TicketToPrOutcome | None, _ClaimState | None, PolicyWriteRefusedError | None]:
    async with background_session(organisation_id, session_factory=session_factory) as session:
        run = await _load_run(session, organisation_id=organisation_id, run_id=run_id)
        ticket_kind, ticket_ref = _ticket_ref_from_run(run)
        branch_name = branch_name_for_ticket(ticket_ref)
        existing = await _load_delivery(
            session,
            organisation_id=organisation_id,
            ticket_ref=ticket_ref,
            repository=repository,
        )
        if existing is not None:
            if allow_resume and existing.status == DELIVERY_STATUS_PENDING and existing.policy_decision_ids:
                return await _resume_claim(
                    session,
                    existing=existing,
                    run=run,
                    ticket_kind=ticket_kind,
                    ticket_ref=ticket_ref,
                    gate=gate,
                )
            return (
                await _deduplicated_outcome(
                    session,
                    run=run,
                    existing=existing,
                    ticket_ref=ticket_ref,
                    repository=repository,
                ),
                None,
                None,
            )
        return await _claim_fresh(
            session,
            run=run,
            ticket_kind=ticket_kind,
            ticket_ref=ticket_ref,
            branch_name=branch_name,
            repository=repository,
            base_branch=base_branch,
            gate=gate,
        )


def _stored_branch_response(branch_ref: str | None) -> dict[str, Any]:
    if branch_ref is None:
        return {}
    return {"ref": branch_ref}


async def _ensure_branch_step(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    organisation_id: uuid.UUID,
    repository: str,
    state: _ClaimState,
    source_host: SourceHostPort,
) -> tuple[_ClaimState, dict[str, Any]]:
    if state.branch_created:
        return state, _stored_branch_response(state.branch_ref)
    if not state.branch_requested:
        await _record_step_intent(
            session_factory,
            organisation_id=organisation_id,
            delivery_id=state.delivery_id,
            lease_token=state.lease_token,
            step="branch",
        )
        state = replace(state, branch_requested=True)
        branch_response = await source_host.create_branch(repository, state.branch_name, from_ref=state.base_branch)
    else:
        existing_branch = await source_host.read_branch(repository, state.branch_name)
        if existing_branch is not None:
            branch_response = existing_branch
        else:
            branch_response = await source_host.create_branch(repository, state.branch_name, from_ref=state.base_branch)
    branch_ref = _first_text(branch_response, ("ref",))
    await _mark_branch_created(
        session_factory,
        organisation_id=organisation_id,
        delivery_id=state.delivery_id,
        lease_token=state.lease_token,
        branch_ref=branch_ref,
    )
    return replace(state, branch_created=True, branch_ref=branch_ref), branch_response


async def _mark_pull_request_response(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    organisation_id: uuid.UUID,
    repository: str,
    state: _ClaimState,
    branch_response: Mapping[str, Any],
    pull_request_response: Mapping[str, Any],
) -> tuple[_ClaimState, str, dict[str, Any]]:
    pull_request_url = _first_text(pull_request_response, ("html_url", "url"))
    if pull_request_url is None:
        raise TicketToPrEvidenceError(
            f"source host pull-request response for {state.ticket_ref!r} omitted the pull request URL",
            error_code="ticket_to_pr.pull_request_url_missing",
        )
    pull_request_number = _pull_request_number(pull_request_response)
    pull_request_evidence = build_pull_request_evidence(
        repository=repository,
        branch_name=state.branch_name,
        branch=branch_response,
        pull_request=pull_request_response,
    )
    await _mark_pull_request_created(
        session_factory,
        organisation_id=organisation_id,
        delivery_id=state.delivery_id,
        lease_token=state.lease_token,
        pull_request_url=pull_request_url,
        pull_request_number=pull_request_number,
        pull_request_evidence=pull_request_evidence,
    )
    updated = replace(
        state,
        pull_request_url=pull_request_url,
        pull_request_number=pull_request_number,
        pull_request_evidence=pull_request_evidence,
    )
    return updated, pull_request_url, pull_request_evidence


async def _ensure_pull_request_step(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    organisation_id: uuid.UUID,
    repository: str,
    state: _ClaimState,
    ticket: Mapping[str, Any],
    branch_response: Mapping[str, Any],
    source_host: SourceHostPort,
) -> tuple[_ClaimState, str, dict[str, Any]]:
    if state.pull_request_url is not None:
        return state, state.pull_request_url, dict(state.pull_request_evidence or {})
    if not state.pull_request_requested:
        await _record_step_intent(
            session_factory,
            organisation_id=organisation_id,
            delivery_id=state.delivery_id,
            lease_token=state.lease_token,
            step="pull_request",
        )
        state = replace(state, pull_request_requested=True)
        pull_request_response = await source_host.create_pull_request(
            repository,
            _pull_request_title(state.ticket_ref, ticket),
            head=state.branch_name,
            base=state.base_branch,
        )
    else:
        existing_pull_request = await source_host.find_pull_request(
            repository,
            head=state.branch_name,
            base=state.base_branch,
        )
        if existing_pull_request is not None:
            pull_request_response = existing_pull_request
        else:
            pull_request_response = await source_host.create_pull_request(
                repository,
                _pull_request_title(state.ticket_ref, ticket),
                head=state.branch_name,
                base=state.base_branch,
            )
    return await _mark_pull_request_response(
        session_factory,
        organisation_id=organisation_id,
        repository=repository,
        state=state,
        branch_response=branch_response,
        pull_request_response=pull_request_response,
    )


async def _ensure_ticket_link_step(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    organisation_id: uuid.UUID,
    state: _ClaimState,
    ticket: Mapping[str, Any],
    pull_request_url: str,
    tracker: TrackerPort,
) -> tuple[_ClaimState, dict[str, Any]]:
    if state.ticket_linked:
        return state, dict(state.ticket_linkage_evidence or {})
    if not state.ticket_link_requested:
        await _record_step_intent(
            session_factory,
            organisation_id=organisation_id,
            delivery_id=state.delivery_id,
            lease_token=state.lease_token,
            step="ticket_link",
        )
        state = replace(state, ticket_link_requested=True)
        link_response = await tracker.link_ticket(state.ticket_ref, pull_request_url)
    else:
        existing_link = await tracker.find_ticket_link(state.ticket_ref, pull_request_url)
        if existing_link is not None:
            link_response = existing_link
        else:
            link_response = await tracker.link_ticket(state.ticket_ref, pull_request_url)
    ticket_linkage = build_ticket_linkage_evidence(
        kind=state.ticket_kind,
        ticket_ref=state.ticket_ref,
        ticket=ticket,
        link=link_response,
    )
    await _mark_ticket_linked(
        session_factory,
        organisation_id=organisation_id,
        delivery_id=state.delivery_id,
        lease_token=state.lease_token,
        ticket_linkage_evidence=ticket_linkage,
    )
    return replace(state, ticket_linked=True, ticket_linkage_evidence=ticket_linkage), ticket_linkage


async def _complete_delivery(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    organisation_id: uuid.UUID,
    run_id: uuid.UUID,
    state: _ClaimState,
    tracker: TrackerPort,
    source_host: SourceHostPort,
    repository: str,
) -> TicketToPrOutcome:
    ticket: Mapping[str, Any] | None = None
    state, branch_response = await _ensure_branch_step(
        session_factory,
        organisation_id=organisation_id,
        repository=repository,
        state=state,
        source_host=source_host,
    )
    if state.pull_request_url is None:
        if ticket is None:
            ticket = await tracker.read_ticket(state.ticket_ref)
        state, pull_request_url, pull_request_evidence = await _ensure_pull_request_step(
            session_factory,
            organisation_id=organisation_id,
            repository=repository,
            state=state,
            ticket=ticket,
            branch_response=branch_response,
            source_host=source_host,
        )
    else:
        pull_request_url = state.pull_request_url
        pull_request_evidence = dict(state.pull_request_evidence or {})
    if not state.ticket_linked:
        if ticket is None:
            ticket = await tracker.read_ticket(state.ticket_ref)
        state, ticket_linkage = await _ensure_ticket_link_step(
            session_factory,
            organisation_id=organisation_id,
            state=state,
            ticket=ticket,
            pull_request_url=pull_request_url,
            tracker=tracker,
        )
    else:
        ticket_linkage = dict(state.ticket_linkage_evidence or {})
    dedupe = build_dedupe_outcome_evidence(
        outcome=DEDUPE_OUTCOME_CREATED,
        ticket_ref=state.ticket_ref,
        repository=repository,
        branch_name=state.branch_name,
        delivery_id=str(state.delivery_id),
        first_run_id=str(state.first_run_id) if state.first_run_id is not None else None,
        pull_request_url=pull_request_url,
    )
    await _finalise_delivery(
        session_factory,
        organisation_id=organisation_id,
        run_id=run_id,
        delivery_id=state.delivery_id,
        lease_token=state.lease_token,
        ticket_linkage=ticket_linkage,
        pull_request_evidence=pull_request_evidence,
        dedupe=dedupe,
        pull_request_url=pull_request_url,
        pull_request_number=state.pull_request_number,
        decision_ids=state.decision_ids,
    )
    return TicketToPrOutcome(
        delivery_id=state.delivery_id,
        ticket_ref=state.ticket_ref,
        repository=repository,
        branch_name=state.branch_name,
        branch_ref=state.branch_ref,
        pull_request_url=pull_request_url,
        pull_request_number=state.pull_request_number,
        deduplicated=False,
        dedupe_outcome=DEDUPE_OUTCOME_CREATED,
        policy_decision_ids=state.decision_ids,
        ticket_linkage_evidence=ticket_linkage,
        pull_request_evidence=pull_request_evidence,
        dedupe_outcome_evidence=dedupe,
    )


async def execute_governed_ticket_to_pr(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    organisation_id: uuid.UUID,
    run_id: uuid.UUID,
    tracker: TrackerPort,
    source_host: SourceHostPort,
    repository: str,
    base_branch: str = "main",
    policy_gate: TicketToPrPolicyGate | None = None,
) -> TicketToPrOutcome:
    """Execute the governed ticket-to-PR loop once for *run_id*.

    Policy decisions for every write action are evaluated, recorded and enforced
    in the claim transaction before any external write happens. The pending
    delivery claim is committed before the external writes and records a durable
    intent before each write step, so a repeated trigger finds the completed
    delivery and records a deduplicated outcome while a partial pending delivery
    is refused a duplicate write. When a caller supplies an explicit
    *policy_gate*, a pending delivery whose recorded decisions exist and allow
    every write action is resumed under a freshly evaluated allowing gate and a
    short-lived write lease; each unrecorded step is reconciled by looking up
    the existing branch, pull request or ticket link before creating anything.
    """
    repository_value = _normalise_repository(repository)
    gate = policy_gate if policy_gate is not None else TicketToPrPolicyGate.default()

    deduped, state, authorization_error = await _claim_or_dedupe(
        session_factory,
        organisation_id=organisation_id,
        run_id=run_id,
        repository=repository_value,
        base_branch=base_branch,
        gate=gate,
        allow_resume=policy_gate is not None,
    )
    if deduped is not None:
        return deduped
    if authorization_error is not None:
        raise authorization_error
    if state is None:
        raise TicketToPrError("ticket-to-PR claim produced no state", error_code="ticket_to_pr.claim_state_missing")
    heartbeat = asyncio.create_task(
        _renew_lease(
            session_factory,
            organisation_id=organisation_id,
            delivery_id=state.delivery_id,
            lease_token=state.lease_token,
        ),
    )
    completed = False
    try:
        outcome = await _complete_delivery(
            session_factory,
            organisation_id=organisation_id,
            run_id=run_id,
            state=state,
            tracker=tracker,
            source_host=source_host,
            repository=repository_value,
        )
        completed = True
        return outcome
    finally:
        heartbeat.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await heartbeat
        if not completed:
            try:
                await _release_lease(
                    session_factory,
                    organisation_id=organisation_id,
                    delivery_id=state.delivery_id,
                    lease_token=state.lease_token,
                )
            except Exception:
                _log.warning("ticket_to_pr.lease_release_failed delivery=%s", state.delivery_id, exc_info=True)


async def read_ticket_to_pr_evidence(
    session: AsyncSession,
    *,
    organisation_id: uuid.UUID,
    run_id: uuid.UUID,
) -> dict[str, Any]:
    """Read the ticket linkage, pull-request and dedupe evidence for one run."""
    rows = await fetch("run", str(run_id), organisation_id, session)
    return {row.key: row.value for row in rows if row.key in _EVIDENCE_KEYS}


__all__ = [
    "TicketToPrError",
    "TicketToPrEvidenceError",
    "TicketToPrIncompleteDeliveryError",
    "TicketToPrInputError",
    "TicketToPrOutcome",
    "branch_name_for_ticket",
    "execute_governed_ticket_to_pr",
    "read_ticket_to_pr_evidence",
]
