"""Governed ticket-to-PR loop with policy-gated writes and idempotent triggers.

The loop runs against a real run record (created by the tracker event intake
path), uses the bound tracker and source-host ports, records each write's policy
decision through the control-plane policy decision point and enforces it through
the thin enforcement point before executing the write, and records ticket
linkage and pull-request evidence with per-field provenance.

Idempotency is keyed by ``(organisation, ticket_ref, repository)``: the first
delivery durably claims one ``ticket_to_pr_deliveries`` row in its own committed
transaction before any external write and creates one branch and one pull
request; a repeated trigger for the same ticket finds the existing row and
records a ``deduplicated`` outcome without performing another external write.
Each external-write step records its progress in the delivery row, so a partial
failure leaves a visible pending claim instead of causing a duplicate branch or
pull request on a later trigger.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from farna.core.check_engine.evidence_layer import append_evidence, fetch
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
)
from farna.db.lifecycle_refs import canonicalise_ref_pair
from farna.db.models.run import Run
from farna.db.models.ticket_to_pr import (
    DELIVERY_STATUS_COMPLETED,
    DELIVERY_STATUS_PENDING,
    TicketToPrDelivery,
)
from farna.db.rls import set_rls_org
from farna.ports.source_host import SourceHostPort
from farna.ports.tracker import TrackerPort

_EVIDENCE_KEYS: frozenset[str] = frozenset(
    {
        TICKET_LINKAGE_EVIDENCE_KEY,
        PULL_REQUEST_EVIDENCE_KEY,
        DEDUPE_OUTCOME_EVIDENCE_KEY,
    },
)

_UNSAFE_BRANCH_CHARS = re.compile(r"[^a-z0-9._/-]+")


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


async def _claim_delivery(
    session: AsyncSession,
    *,
    run: Run,
    ticket_ref: str,
    repository: str,
    branch_name: str,
    decision_ids: tuple[str, ...],
) -> tuple[TicketToPrDelivery, bool]:
    delivery = TicketToPrDelivery(
        organisation_id=run.organisation_id,
        ticket_ref=ticket_ref,
        repository=repository,
        status=DELIVERY_STATUS_PENDING,
        branch_name=branch_name,
        first_run_id=run.id,
        policy_decision_ids=list(decision_ids),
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
    branch_ref: str | None,
) -> None:
    async with session_factory() as session, session.begin():
        await set_rls_org(session, organisation_id)
        delivery = await _load_pending_delivery(session, organisation_id=organisation_id, delivery_id=delivery_id)
        delivery.branch_created = True
        delivery.branch_ref = branch_ref
        await session.flush()


async def _mark_pull_request_created(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    organisation_id: uuid.UUID,
    delivery_id: uuid.UUID,
    pull_request_url: str,
    pull_request_number: int | None,
    pull_request_evidence: Mapping[str, Any],
) -> None:
    async with session_factory() as session, session.begin():
        await set_rls_org(session, organisation_id)
        delivery = await _load_pending_delivery(session, organisation_id=organisation_id, delivery_id=delivery_id)
        delivery.pull_request_url = pull_request_url
        delivery.pull_request_number = pull_request_number
        delivery.pull_request_evidence = dict(pull_request_evidence)
        await session.flush()


async def _mark_ticket_linked(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    organisation_id: uuid.UUID,
    delivery_id: uuid.UUID,
    ticket_linkage_evidence: Mapping[str, Any],
) -> None:
    async with session_factory() as session, session.begin():
        await set_rls_org(session, organisation_id)
        delivery = await _load_pending_delivery(session, organisation_id=organisation_id, delivery_id=delivery_id)
        delivery.ticket_linked = True
        delivery.ticket_linkage_evidence = dict(ticket_linkage_evidence)
        await session.flush()


async def _finalise_delivery(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    organisation_id: uuid.UUID,
    run_id: uuid.UUID,
    delivery_id: uuid.UUID,
    ticket_linkage: Mapping[str, Any],
    pull_request_evidence: Mapping[str, Any],
    dedupe: Mapping[str, Any],
    pull_request_url: str,
    pull_request_number: int | None,
    decision_ids: tuple[str, ...],
) -> None:
    async with session_factory() as session, session.begin():
        await set_rls_org(session, organisation_id)
        run = await _load_run(session, organisation_id=organisation_id, run_id=run_id)
        delivery = await _load_pending_delivery(session, organisation_id=organisation_id, delivery_id=delivery_id)
        delivery.status = DELIVERY_STATUS_COMPLETED
        delivery.pull_request_url = pull_request_url
        delivery.pull_request_number = pull_request_number
        delivery.ticket_linkage_evidence = dict(ticket_linkage)
        delivery.pull_request_evidence = dict(pull_request_evidence)
        delivery.policy_decision_ids = list(decision_ids)
        delivery.completed_at = datetime.now(UTC)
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
    decision_ids: tuple[str, ...]
    first_run_id: uuid.UUID | None
    branch_created: bool = False
    branch_ref: str | None = None
    pull_request_url: str | None = None
    pull_request_number: int | None = None
    pull_request_evidence: Mapping[str, Any] | None = None
    ticket_linked: bool = False
    ticket_linkage_evidence: Mapping[str, Any] | None = None


async def _claim_or_dedupe(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    organisation_id: uuid.UUID,
    run_id: uuid.UUID,
    repository: str,
    gate: TicketToPrPolicyGate,
    allow_resume: bool,
) -> tuple[TicketToPrOutcome | None, _ClaimState | None, PolicyWriteRefusedError | None]:
    async with session_factory() as session, session.begin():
        await set_rls_org(session, organisation_id)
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
            if allow_resume and existing.status == DELIVERY_STATUS_PENDING and existing.branch_created and existing.policy_decision_ids:
                return None, _resume_state(existing, ticket_kind, ticket_ref), None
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

        authorization_error: PolicyWriteRefusedError | None = None
        authorizations: tuple[WritePolicyAuthorization, ...] = ()
        try:
            authorizations = await _authorize_writes(
                session,
                gate=gate,
                organisation_id=organisation_id,
                subject=f"run:{run.id}",
            )
        except PolicyWriteRefusedError as exc:
            authorization_error = exc
        if authorization_error is None:
            decision_ids = tuple(str(auth.decision_id) for auth in authorizations)
            delivery, claimed = await _claim_delivery(
                session,
                run=run,
                ticket_ref=ticket_ref,
                repository=repository,
                branch_name=branch_name,
                decision_ids=decision_ids,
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
                decision_ids=decision_ids,
                first_run_id=run.id,
            )
            return None, state, None
    return None, None, authorization_error


def _resume_state(existing: TicketToPrDelivery, ticket_kind: str, ticket_ref: str) -> _ClaimState:
    return _ClaimState(
        delivery_id=existing.id,
        ticket_ref=ticket_ref,
        ticket_kind=ticket_kind,
        branch_name=existing.branch_name,
        decision_ids=tuple(str(value) for value in existing.policy_decision_ids or ()),
        first_run_id=existing.first_run_id,
        branch_created=True,
        branch_ref=existing.branch_ref,
        pull_request_url=existing.pull_request_url,
        pull_request_number=existing.pull_request_number,
        pull_request_evidence=dict(existing.pull_request_evidence or {}),
        ticket_linked=existing.ticket_linked,
        ticket_linkage_evidence=dict(existing.ticket_linkage_evidence or {}),
    )


async def _complete_delivery(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    organisation_id: uuid.UUID,
    run_id: uuid.UUID,
    state: _ClaimState,
    tracker: TrackerPort,
    source_host: SourceHostPort,
    repository: str,
    base_branch: str,
) -> TicketToPrOutcome:
    ticket: Mapping[str, Any] | None = None
    if not state.branch_created:
        ticket = await tracker.read_ticket(state.ticket_ref)
        branch_response = await source_host.create_branch(repository, state.branch_name, from_ref=base_branch)
        branch_ref = _first_text(branch_response, ("ref",))
        await _mark_branch_created(
            session_factory,
            organisation_id=organisation_id,
            delivery_id=state.delivery_id,
            branch_ref=branch_ref,
        )
    else:
        branch_response = _stored_branch_response(state.branch_ref)

    if state.pull_request_url is None:
        if ticket is None:
            ticket = await tracker.read_ticket(state.ticket_ref)
        pull_request_response = await source_host.create_pull_request(
            repository,
            _pull_request_title(state.ticket_ref, ticket),
            head=state.branch_name,
            base=base_branch,
        )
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
            pull_request_url=pull_request_url,
            pull_request_number=pull_request_number,
            pull_request_evidence=pull_request_evidence,
        )
    else:
        pull_request_url = state.pull_request_url
        pull_request_number = state.pull_request_number
        pull_request_evidence = dict(state.pull_request_evidence or {})

    if not state.ticket_linked:
        if ticket is None:
            ticket = await tracker.read_ticket(state.ticket_ref)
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
            ticket_linkage_evidence=ticket_linkage,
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
        ticket_linkage=ticket_linkage,
        pull_request_evidence=pull_request_evidence,
        dedupe=dedupe,
        pull_request_url=pull_request_url,
        pull_request_number=pull_request_number,
        decision_ids=state.decision_ids,
    )
    return TicketToPrOutcome(
        delivery_id=state.delivery_id,
        ticket_ref=state.ticket_ref,
        repository=repository,
        branch_name=state.branch_name,
        branch_ref=state.branch_ref if state.branch_created else _first_text(branch_response, ("ref",)),
        pull_request_url=pull_request_url,
        pull_request_number=pull_request_number,
        deduplicated=False,
        dedupe_outcome=DEDUPE_OUTCOME_CREATED,
        policy_decision_ids=state.decision_ids,
        ticket_linkage_evidence=ticket_linkage,
        pull_request_evidence=pull_request_evidence,
        dedupe_outcome_evidence=dedupe,
    )


def _stored_branch_response(branch_ref: str | None) -> dict[str, Any]:
    if branch_ref is None:
        return {}
    return {"ref": branch_ref}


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
    delivery claim is committed before the external writes and each completed
    write step is recorded, so a repeated trigger cannot create a second branch
    or pull request. A repeated trigger finds the completed delivery and records
    a deduplicated outcome; a partial pending delivery records a pending
    outcome and refuses duplicate writes. When a caller supplies an explicit
    *policy_gate*, a pending delivery whose branch already exists resumes the
    remaining unrecorded write steps under the original recorded policy
    decisions instead of duplicating the branch.
    """
    repository_value = _normalise_repository(repository)
    gate = policy_gate if policy_gate is not None else TicketToPrPolicyGate.default()

    deduped, state, authorization_error = await _claim_or_dedupe(
        session_factory,
        organisation_id=organisation_id,
        run_id=run_id,
        repository=repository_value,
        gate=gate,
        allow_resume=policy_gate is not None,
    )
    if deduped is not None:
        return deduped
    if authorization_error is not None:
        raise authorization_error
    if state is None:
        raise TicketToPrError("ticket-to-PR claim produced no state", error_code="ticket_to_pr.claim_state_missing")
    return await _complete_delivery(
        session_factory,
        organisation_id=organisation_id,
        run_id=run_id,
        state=state,
        tracker=tracker,
        source_host=source_host,
        repository=repository_value,
        base_branch=base_branch,
    )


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
