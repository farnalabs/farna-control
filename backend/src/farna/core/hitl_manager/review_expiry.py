"""Record a HITL review that EXPIRED unanswered (FAR-1854).

The FAR-648 terminalizer (``cron_helpers._terminalize_expired_hitl_reviews``)
cancels an ``awaiting_human`` run whose gate expired, writing
``status='cancelled'`` with ``cancel_reason='hitl_review_expired'``. Before
this module the only record of that outcome was the run-level
``run.sweep_terminalised`` event, which names the run but never the gate and
never says the review went unanswered. The gate row then keeps
``decision IS NULL`` while the run is terminal, and both
:meth:`HITLManager.list_pending` and ``GET /hitl/reviews`` fence undecided
gates to actionable run statuses — so the expired review disappears from
every pending surface with no gate-level evidence anywhere.

This module appends that evidence: one explicit ``hitl.review_expired``
event per UNADJUDICATED gate on a run the sweep cancelled for expiry. It is
deliberately NOT a verdict:

* ``outcome`` is ``expired_undecided`` and ``decision`` is ``null`` — nothing
  here may ever read as an approval or a rejection.
* Only gates that are still ``decision IS NULL`` are recorded. A gate decided
  before the sweep ran already has its own decision event and gets no expiry
  event (a decision is not an expiry, even when the run was later cancelled).
* The run is re-verified here: only a run whose ``cancel_reason`` or
  ``error_code`` is the expiry marker is considered. The sweep hands this
  helper EVERY terminalised run id (from all terminalizers), so the marker
  check is what confines it to the expiry class.

Once-only evidence (FAR-3162)
-----------------------------
The run-scoped ``hitl.gate_decided`` event is the one the run's signed evidence
pack collects, and a run can be handed to this helper more than once (a retried
reconcile tick, or a re-driven stale list). A gate must therefore record its
run-scoped expiry evidence AT MOST ONCE across retries and CONCURRENT
invocations, or the pack carries two terminal outcomes for one gate with no way
to tell which is authoritative. The guard is an atomic claim on the claim row:
:func:`_record_run_evidence` runs
``UPDATE hitl_claims SET expiry_evidence_recorded_at = ... WHERE
expiry_evidence_recorded_at IS NULL RETURNING id`` and, only when that row is
claimed, appends the run-scoped event IN THE SAME TRANSACTION. A gate already
recorded (or concurrently claimed) is skipped and never counted; a failed append
rolls the marker back, so a later tick can still record it. See
:func:`_expiry_claim_update` for why the read-then-write is atomic.

Both appends carry SYSTEM-actor provenance: no fabricated user, an honest
``actor_source``, and fail-open WITH a log. The run-scoped event is written
through :func:`farna.core.audit_logger.append_audit_event` inside the claim
transaction (so the marker and the evidence commit together); the gate-level
event goes through
:func:`farna.core.audit_logger.background.append_background_audit_event` in its
own transaction, independently, and is attempted only on the invocation that
claimed the gate (so it is written once too). This runs after the sweep's
transactions have committed — an audit failure must never undo the cancellation
(best-effort, never silent).
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any, Final

from sqlalchemy import or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from farna.core.audit_logger import append_audit_event
from farna.core.audit_logger.background import append_background_audit_event
from farna.core.audit_logger.labels import SYSTEM_ACTOR
from farna.core.hitl_manager.evidence import (
    OUTCOME_EXPIRED_UNDECIDED,
    REQUIRED_APPROVALS,
    RUN_EVIDENCE_EVENT_TYPE,
    build_run_scoped_gate_evidence_payload,
    gate_label_from_config,
    node_id_from_context,
)
from farna.db.background import background_session
from farna.db.models.hitl_claim import HitlClaim
from farna.db.models.run import CANCEL_REASON_HITL_REVIEW_EXPIRED, Run

_log = logging.getLogger(__name__)

#: Gate-level audit event: the review reached its deadline with no decision.
EXPIRY_EVENT_TYPE: Final[str] = "hitl.review_expired"

#: The only outcome this module records. Never a verdict — a missing decision
#: is not an approval, a rejection or a manual delivery.
EXPIRY_OUTCOME: Final[str] = "expired_undecided"

#: Background process provenance stamped by ``append_background_audit_event``.
_EXPIRY_ACTOR_SOURCE: Final[str] = "dispatcher_reconcile"

#: Dedicated log key — an append failure is loud and attributable, never silent.
EXPIRY_AUDIT_LOG_KEY: Final[str] = "cron_helpers.review_expiry_audit_failed"

_SUMMARY: Final[str] = "HITL review expired unanswered; no verdict was recorded"


def _expiry_gate_select(org_id: uuid.UUID, run_ids: Sequence[uuid.UUID]) -> Any:
    """SELECT the still-undecided gates on runs cancelled for expiry.

    ``decision IS NULL`` is the whole point: a gate decided before the sweep
    already has its own decision event and must never be re-labelled as
    expired. ``cancel_reason``/``error_code`` re-verify the run is an EXPIRY
    cancellation — the sweep passes ids from every terminalizer, and this
    predicate is what keeps non-expiry cancellations out.
    """
    return (
        select(
            HitlClaim.id,
            HitlClaim.run_id,
            HitlClaim.review_id,
            Run.cancel_reason,
            HitlClaim.gate_config_json,
            HitlClaim.context_json,
            HitlClaim.revision,
        )
        .join(Run, Run.id == HitlClaim.run_id)
        .where(
            HitlClaim.organisation_id == org_id,
            HitlClaim.run_id.in_(list(run_ids)),
            HitlClaim.decision.is_(None),
            Run.organisation_id == org_id,
            or_(
                Run.cancel_reason == CANCEL_REASON_HITL_REVIEW_EXPIRED,
                Run.error_code == CANCEL_REASON_HITL_REVIEW_EXPIRED,
            ),
        )
    )


def _expiry_claim_update(org_id: uuid.UUID, claim_id: uuid.UUID) -> Any:
    """The atomic once-only claim for one gate's expiry evidence.

    A single ``UPDATE ... WHERE expiry_evidence_recorded_at IS NULL RETURNING id``
    is the idempotency guard. It is deliberately NOT a read-then-write: under
    Postgres READ COMMITTED a concurrent invocation that reaches this UPDATE
    blocks on the row lock, then re-evaluates the ``IS NULL`` predicate against
    the now-committed row, finds the marker set, and matches zero rows — so
    exactly one invocation ever claims a gate. The marker is stamped with the
    application clock (it records *when* the evidence was written, not a
    business fact) and, critically, in the SAME transaction that appends the
    run-scoped evidence (see :func:`_record_run_evidence`), so the claim commits
    only when the evidence does.
    """
    return (
        update(HitlClaim)
        .where(
            HitlClaim.id == claim_id,
            HitlClaim.organisation_id == org_id,
            HitlClaim.expiry_evidence_recorded_at.is_(None),
        )
        .values(expiry_evidence_recorded_at=datetime.now(UTC))
        .returning(HitlClaim.id)
    )


def _with_system_actor(payload: dict[str, Any]) -> dict[str, Any]:
    """Stamp the SYSTEM-actor provenance keys, mirroring ``_system_payload``.

    The run-scoped expiry evidence is appended through ``append_audit_event``
    (not ``append_background_audit_event``) so it can share the claim
    transaction, so the two payload markers that wrapper adds — ``actor`` and
    ``actor_source`` — are added here instead. The resulting payload is exactly
    the one the background wrapper would have written (FAR-3152 payload
    unchanged): no fabricated user, and an honest background provenance label.
    """
    payload.setdefault("actor", SYSTEM_ACTOR)
    payload.setdefault("actor_source", _EXPIRY_ACTOR_SOURCE)
    return payload


async def _select_expiry_gates(
    factory: async_sessionmaker[AsyncSession],
    *,
    org_id: uuid.UUID,
    run_ids: Sequence[uuid.UUID],
) -> list[Any]:
    """Read the undecided gates for one org in its own RLS-scoped session.

    ADR 070 §3: the selection joins ``runs`` (the runs family gains a team
    predicate in Phase 1B) with no end-user identity, so the session is a
    ``background_session`` — org scope plus the execution-context grant. An
    org-only session would return zero rows under the team predicate and record
    no expiry evidence while reporting success.
    """
    async with background_session(org_id, session_factory=factory) as session:
        result = await session.execute(_expiry_gate_select(org_id, run_ids))
        return list(result.all())


async def _read_expiry_gates(
    factory: async_sessionmaker[AsyncSession],
    *,
    org_id: uuid.UUID,
    run_ids: Sequence[uuid.UUID],
) -> list[Any]:
    """Read the expiry gates, failing OPEN (with a log) on any read error.

    The cancellation this records has already committed, so a failed read is
    logged under :data:`EXPIRY_AUDIT_LOG_KEY` and treated as "no gates" —
    never allowed to undo the sweep. ``CancelledError`` always propagates.
    """
    try:
        return await _select_expiry_gates(factory, org_id=org_id, run_ids=run_ids)
    except asyncio.CancelledError:
        raise
    except Exception:
        # The read failed: log loudly and keep going — the cancellation is
        # already committed and must never be undone by its own record.
        _log.warning(
            EXPIRY_AUDIT_LOG_KEY,
            extra={"org_id": str(org_id), "run_count": len(run_ids), "stage": "select"},
            exc_info=True,
        )
        return []


async def _append_expiry_event(
    factory: async_sessionmaker[AsyncSession],
    *,
    org_id: uuid.UUID,
    claim_id: uuid.UUID,
    run_id: uuid.UUID,
    review_id: str,
    cancel_reason: str,
) -> bool:
    """Append one ``hitl.review_expired`` event; False when it fails open.

    ``append_background_audit_event`` already fails open with a log; this
    wrapper is defensive so an unexpected raise can never turn the record of a
    completed cancellation into a tick failure. ``CancelledError`` always
    propagates.
    """
    payload: dict[str, Any] = {
        "summary": _SUMMARY,
        "pipeline_run_id": str(run_id),
        "node_id": review_id,
        "outcome": EXPIRY_OUTCOME,
        # Explicit NULL: no verdict was recorded. This key must be
        # present so a reader can tell "no decision" from "field
        # omitted" without inferring it.
        "decision": None,
        "cancel_reason": cancel_reason,
    }
    try:
        return await append_background_audit_event(
            factory,
            org_id=org_id,
            event_type=EXPIRY_EVENT_TYPE,
            resource_type="hitl_claim",
            resource_id=claim_id,
            actor_source=_EXPIRY_ACTOR_SOURCE,
            payload_json=payload,
            log_key=EXPIRY_AUDIT_LOG_KEY,
        )
    except asyncio.CancelledError:
        raise
    except Exception:
        # Defensive: append_background_audit_event already fails open with a
        # log. If it ever raises instead, never let the record of a completed
        # cancellation become a tick failure.
        _log.warning(
            EXPIRY_AUDIT_LOG_KEY,
            extra={
                "org_id": str(org_id),
                "run_id": str(run_id),
                "review_id": review_id,
                "stage": "append",
            },
            exc_info=True,
        )
        return False


async def _record_run_evidence(
    factory: async_sessionmaker[AsyncSession],
    *,
    org_id: uuid.UUID,
    claim_id: uuid.UUID,
    run_id: uuid.UUID,
    review_id: str,
    gate_config: Any,
    context_json: Any,
    revision: Any,
) -> bool:
    """Claim a gate's expiry evidence and append it, atomically (FAR-3162).

    The run's signed evidence pack collects only ``resource_type="run"`` events,
    so the run-scoped ``hitl.gate_decided`` event is what makes the expiry visible
    in the pack (FAR-3152). ``decision`` is honestly ``None`` (the claim row
    recorded no verdict) while ``outcome`` is ``expired_undecided``. ``node_id``
    comes from the fire-time briefing and is ``None`` when absent -- the gate id
    is never substituted for it. No actor is recorded -- an expiry is the absence
    of a human decision.

    The claim marker UPDATE and this append run in ONE transaction (a
    ``background_session``): the marker commits only if the append commits, so a
    failed append rolls the marker back and a later tick can still record the
    gate. Returns ``True`` only when THIS invocation claimed the gate and wrote
    the evidence; ``False`` when the gate was already recorded or was claimed by a
    concurrent invocation, in which case nothing is written and nothing is
    counted. A raise (a genuine append failure) propagates to the caller, whose
    transaction rollback clears the marker.
    """
    payload = build_run_scoped_gate_evidence_payload(
        review_id=review_id,
        run_id=str(run_id),
        node_id=node_id_from_context(context_json),
        gate_label=gate_label_from_config(gate_config),
        decision=None,
        outcome=OUTCOME_EXPIRED_UNDECIDED,
        reason=None,
        output_modified=False,
        revision=revision if isinstance(revision, str) and revision else None,
        decided_at=None,
        credential_class=None,
        required_approvals=REQUIRED_APPROVALS,
    )
    async with background_session(org_id, session_factory=factory) as session:
        claimed = (await session.execute(_expiry_claim_update(org_id, claim_id))).first()
        if claimed is None:
            # Already recorded by an earlier tick, or claimed by a concurrent
            # invocation that is committing the evidence right now. Write
            # nothing and count nothing.
            return False
        await append_audit_event(
            session,
            org_id=org_id,
            event_type=RUN_EVIDENCE_EVENT_TYPE,
            actor_user_id=None,
            resource_type="run",
            resource_id=run_id,
            payload_json=_with_system_actor(payload),
        )
    return True


async def record_review_expiry_outcomes(
    factory: async_sessionmaker[AsyncSession],
    cancelled: Sequence[tuple[uuid.UUID, uuid.UUID]],
) -> int:
    """Append one ``hitl.review_expired`` event per undecided expired gate.

    Args:
        factory: Session factory for the RLS-scoped read and each audit append.
        cancelled: ``(run_id, org_id)`` pairs collected by
            ``dispatcher_reconcile`` for THIS tick. The list covers every
            terminalizer, so entries whose run was not cancelled for expiry are
            filtered out by the selection predicate.

    Returns:
        The number of gates whose RUN-SCOPED expiry evidence was written. Each
        recorded gate writes TWO events: the run-scoped ``hitl.gate_decided``
        evidence and the gate-level ``hitl.review_expired`` event. The run-scoped
        evidence is claimed atomically (FAR-3162): a gate already recorded — by a
        retried tick or a concurrent invocation — is skipped and NOT counted, so
        each gate contributes at most one terminal outcome to its run's pack. The
        run-scoped append and its claim marker commit together; the gate-level
        event is appended afterwards, independently, and is attempted only on the
        invocation that claimed the gate (so it too is written once). Never raises
        for an audit failure: this runs after the cancellation has committed, so a
        failure is logged under :data:`EXPIRY_AUDIT_LOG_KEY` and swallowed (fail
        open, with a log) — the next tick can still claim and record the gate.
        ``CancelledError`` always propagates.
    """
    if not cancelled:
        return 0

    by_org: dict[uuid.UUID, list[uuid.UUID]] = {}
    for run_id, org_id in cancelled:
        by_org.setdefault(org_id, []).append(run_id)

    recorded = 0
    for org_id, run_ids in by_org.items():
        gates = await _read_expiry_gates(factory, org_id=org_id, run_ids=run_ids)
        for claim_id, run_id, review_id, cancel_reason, gate_config, context_json, revision in gates:
            # Claim the gate and append the run-scoped evidence in one
            # transaction. A failure rolls the claim back (so a retry can still
            # record it) and must never break the sweep — log and move on. The
            # gate-level event is only attempted once the claim succeeded, so it
            # too is written at most once.
            try:
                run_recorded = await _record_run_evidence(
                    factory,
                    org_id=org_id,
                    claim_id=claim_id,
                    run_id=run_id,
                    review_id=review_id,
                    gate_config=gate_config,
                    context_json=context_json,
                    revision=revision,
                )
            except asyncio.CancelledError:
                raise
            except Exception:
                _log.warning(
                    EXPIRY_AUDIT_LOG_KEY,
                    extra={
                        "org_id": str(org_id),
                        "run_id": str(run_id),
                        "review_id": review_id,
                        "stage": "claim_run_evidence",
                    },
                    exc_info=True,
                )
                continue
            if not run_recorded:
                continue
            recorded += 1
            await _append_expiry_event(
                factory,
                org_id=org_id,
                claim_id=claim_id,
                run_id=run_id,
                review_id=review_id,
                cancel_reason=cancel_reason,
            )

    return recorded
