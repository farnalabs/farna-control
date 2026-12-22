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

Two independent, at-most-once records (FAR-3162)
------------------------------------------------
Each gate records TWO events, and each has its OWN idempotency marker on the
claim row so the two are independent:

* the gate-level ``hitl.review_expired`` event, guarded by
  ``expiry_gate_event_recorded_at``;
* the run-scoped ``hitl.gate_decided`` event (the one the run's signed pack
  collects, FAR-3152), guarded by ``expiry_evidence_recorded_at``.

Each is written in its OWN transaction: the atomic
``UPDATE hitl_claims SET <marker> = ... WHERE id = ... AND organisation_id = ...
AND decision IS NULL AND <marker> IS NULL RETURNING id`` claims that marker, and
only then is that event appended -- in the same transaction -- so the marker and
its event commit together and a failed append rolls both back. Each event is
therefore at-most-once across retries and CONCURRENT invocations: a marker
already set, concurrently claimed, or a gate since decided is skipped and never
re-written.

The two records are attempted INDEPENDENTLY: a failure of one is logged under
:data:`EXPIRY_AUDIT_LOG_KEY` and neither suppresses nor rolls back the other, so a
single failure loses at most one event. Each is appended through
:func:`farna.core.audit_logger.append_audit_event` on its claim transaction with
SYSTEM-actor provenance (no fabricated user, an honest ``actor_source``). The row
lock each claim takes is bounded (``set_mutation_row_lock_timeout``) so a
contended row fails fast instead of hanging a tick.

Bounded re-drive
---------------------------
The production caller (``dispatcher_reconcile``) passes only THIS tick's
terminalized run ids, so a run is not handed to
:func:`record_review_expiry_outcomes` again once it has left that set; a transient
failure of one event would otherwise be lost permanently. The two NULL-able
markers make the outstanding work discoverable, and
:func:`record_pending_expiry_evidence` re-drives it: on every reconcile tick, for
each organisation (independent of this tick's terminalizations), it selects the
terminal expiry gates whose run-scoped OR gate-level marker is still NULL
(oldest first, bounded) and records only the missing event(s) through the SAME
at-most-once, failure-isolated helpers. A gate already recorded is skipped. It
never re-opens or alters run state.

Legacy safety: a gate that expired BEFORE the markers existed (pre-0377) carries
its event(s) with NULL markers, so a naive re-drive would DUPLICATE what the old
code already wrote. Migration 0378 backfills each marker from the matching event
before the re-drive can observe the row:

* a gate that expired after FAR-3152 has BOTH events, so BOTH markers are
  backfilled and the re-drive skips it entirely;
* a gate that expired BEFORE FAR-3152 has ONLY the gate-level ``hitl.review_expired``
  event (the run-scoped ``hitl.gate_decided`` did not exist yet). Its gate-level
  marker is backfilled and skipped, but its run-scoped marker stays NULL, so the
  re-drive adds that one run-scoped event exactly once -- marked as backfilled
  (``reason="evidence_backfill"``) so it is honest about being created after the
  fact rather than looking contemporaneous.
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
from farna.db.crud.row_lock import set_mutation_row_lock_timeout
from farna.db.models.hitl_claim import HitlClaim
from farna.db.models.run import CANCEL_REASON_HITL_REVIEW_EXPIRED, TERMINAL_STATUSES, Run

_log = logging.getLogger(__name__)

#: Gate-level audit event: the review reached its deadline with no decision.
EXPIRY_EVENT_TYPE: Final[str] = "hitl.review_expired"

#: The only outcome this module records. Never a verdict — a missing decision
#: is not an approval, a rejection or a manual delivery.
EXPIRY_OUTCOME: Final[str] = "expired_undecided"

#: Background process provenance stamped into each event's payload.
_EXPIRY_ACTOR_SOURCE: Final[str] = "dispatcher_reconcile"

#: Dedicated log key — an append failure is loud and attributable, never silent.
EXPIRY_AUDIT_LOG_KEY: Final[str] = "cron_helpers.review_expiry_audit_failed"

_SUMMARY: Final[str] = "HITL review expired unanswered; no verdict was recorded"

#: Default per-org batch bound for the pending-expiry re-drive. Small
#: so the every-tick query stays cheap and a large backlog drains gradually; the
#: caller also wraps the whole re-drive in a hard time budget.
DEFAULT_PENDING_EXPIRY_REDRIVE_LIMIT: Final[int] = 50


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
                Run.error_code.in_(("hitl_review_expired", "hitl.review_expired")),
            ),
        )
    )


def _pending_expiry_gate_select(org_id: uuid.UUID, limit: int) -> Any:
    """SELECT terminal expiry gates whose marker(s) are still NULL, oldest first.

    The FAR-3190 re-drive query: a still-undecided gate on a run cancelled for
    review expiry whose run-scoped marker OR gate-level marker is still NULL.
    ``Run.status.in_(TERMINAL_STATUSES)`` re-verifies the run is terminal;
    ``cancel_reason``/``error_code`` re-verify it is an EXPIRY cancellation
    (mirroring :func:`_expiry_gate_select`). Both marker columns are returned so
    the caller records only the missing event, never a no-op claim on the marker
    that is already set.

    Ordered oldest-first by the real expiry deadline (``terminalize_at``; ``id``
    is the tiebreak). ``terminalize_at`` is the absolute deadline stamped at fire
    time and is NOT reset on a claim, unlike ``expires_at`` (the claim TTL, which a
    claim re-arms). The partial index ``ix_hitl_claims_pending_expiry`` (migration
    0378) carries ``(organisation_id, terminalize_at, id)`` with the same
    ``decision IS NULL AND (both markers NULL)`` predicate, so this is an
    index-ordered scan of the partial set. That predicate also holds currently-OPEN
    gates (undecided, both markers still NULL); the ``runs`` join (expiry cancel +
    terminal status) is what narrows it to the EXPIRED gates this re-drive targets.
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
            HitlClaim.expiry_gate_event_recorded_at,
            HitlClaim.expiry_evidence_recorded_at,
        )
        .join(Run, Run.id == HitlClaim.run_id)
        .where(
            HitlClaim.organisation_id == org_id,
            HitlClaim.decision.is_(None),
            Run.organisation_id == org_id,
            Run.status.in_(sorted(TERMINAL_STATUSES)),
            or_(
                Run.cancel_reason == CANCEL_REASON_HITL_REVIEW_EXPIRED,
                Run.error_code.in_(("hitl_review_expired", "hitl.review_expired")),
            ),
            or_(
                HitlClaim.expiry_evidence_recorded_at.is_(None),
                HitlClaim.expiry_gate_event_recorded_at.is_(None),
            ),
        )
        .order_by(HitlClaim.terminalize_at.asc().nulls_last(), HitlClaim.id.asc())
        .limit(limit)
    )


def _run_scoped_claim_update(org_id: uuid.UUID, claim_id: uuid.UUID) -> Any:
    """The atomic once-only claim for a gate's RUN-SCOPED expiry evidence.

    A single ``UPDATE ... WHERE expiry_evidence_recorded_at IS NULL RETURNING id``
    is the idempotency guard for the run-scoped ``hitl.gate_decided`` event. It is
    deliberately NOT a read-then-write: under Postgres READ COMMITTED a concurrent
    invocation that reaches this UPDATE blocks on the row lock, then re-evaluates
    the predicate against the now-committed row, finds the marker set, and matches
    zero rows — so exactly one invocation ever claims it.

    The predicate also re-verifies ``decision IS NULL`` ATOMICALLY (a gate decided
    between the read and this UPDATE is not recorded as expired) and scopes to the
    organisation (a claim id from another organisation matches nothing). The
    marker is stamped in the SAME transaction that appends the run-scoped event
    (see :func:`_record_run_scoped_evidence`), so the claim commits only when the
    event does.
    """
    return (
        update(HitlClaim)
        .where(
            HitlClaim.id == claim_id,
            HitlClaim.organisation_id == org_id,
            HitlClaim.decision.is_(None),
            HitlClaim.expiry_evidence_recorded_at.is_(None),
        )
        .values(expiry_evidence_recorded_at=datetime.now(UTC))
        .returning(HitlClaim.id)
    )


def _gate_event_claim_update(org_id: uuid.UUID, claim_id: uuid.UUID) -> Any:
    """The atomic once-only claim for a gate's GATE-LEVEL ``hitl.review_expired``.

    The exact same guard shape as :func:`_run_scoped_claim_update`, on its OWN
    marker (``expiry_gate_event_recorded_at``), so the gate-level event is
    at-most-once independently of the run-scoped one. See that function for why the
    conditional UPDATE (not a read-then-write) is what makes the claim atomic.
    """
    return (
        update(HitlClaim)
        .where(
            HitlClaim.id == claim_id,
            HitlClaim.organisation_id == org_id,
            HitlClaim.decision.is_(None),
            HitlClaim.expiry_gate_event_recorded_at.is_(None),
        )
        .values(expiry_gate_event_recorded_at=datetime.now(UTC))
        .returning(HitlClaim.id)
    )


def _with_system_actor(payload: dict[str, Any]) -> dict[str, Any]:
    """Stamp the SYSTEM-actor provenance keys, mirroring ``_system_payload``.

    Both expiry events are appended through ``append_audit_event`` (not
    ``append_background_audit_event``) so each can share its own claim
    transaction, so the two payload markers that wrapper adds — ``actor`` and
    ``actor_source`` — are added here instead. The resulting payload is exactly
    the one the background wrapper would have written: no fabricated user, and an
    honest background provenance label. The two payload SHAPES are otherwise the
    normal-path ones — a re-driven gate-level payload additionally carries
    ``backfilled: true`` (set by :func:`_build_gate_level_payload`, not here), and
    a re-driven run-scoped payload carries ``reason="evidence_backfill"``.
    """
    payload.setdefault("actor", SYSTEM_ACTOR)
    payload.setdefault("actor_source", _EXPIRY_ACTOR_SOURCE)
    return payload


def _build_gate_level_payload(*, run_id: uuid.UUID, review_id: str, cancel_reason: str, backfilled: bool = False) -> dict[str, Any]:
    """The gate-level ``hitl.review_expired`` payload.

    ``decision`` is explicitly ``None`` — no verdict was recorded — so a reader
    can tell "no decision" from "field omitted" without inferring it. When the
    re-drive writes this event for a gate whose original write was lost, it sets
    ``backfilled: true`` so the evidence does not look contemporaneous with the
    expiry; the normal (this-tick) path never sets it.
    """
    payload: dict[str, Any] = {
        "summary": _SUMMARY,
        "pipeline_run_id": str(run_id),
        "node_id": review_id,
        "outcome": EXPIRY_OUTCOME,
        "decision": None,
        "cancel_reason": cancel_reason,
    }
    if backfilled:
        payload["backfilled"] = True
    return payload


def _build_run_scoped_payload(
    *,
    review_id: str,
    run_id: uuid.UUID,
    gate_config: Any,
    context_json: Any,
    revision: Any,
    backfilled: bool = False,
) -> dict[str, Any]:
    """The run-scoped ``hitl.gate_decided`` expiry payload (FAR-3152).

    ``decision`` is honestly ``None`` (the claim row recorded no verdict) while
    ``outcome`` is ``expired_undecided``. ``node_id`` comes from the fire-time
    briefing and is ``None`` when absent -- the gate id is never substituted for
    it. No actor is recorded -- an expiry is the absence of a human decision.

    When the re-drive writes this event, it stamps ``reason="evidence_backfill"``
    so a pre-FAR-3152 gate's missing run-scoped record is marked as evidence
    created after the fact, not as a contemporaneous decision. The normal path
    leaves ``reason`` ``None`` (unchanged).
    """
    return build_run_scoped_gate_evidence_payload(
        review_id=review_id,
        run_id=str(run_id),
        node_id=node_id_from_context(context_json),
        gate_label=gate_label_from_config(gate_config),
        decision=None,
        outcome=OUTCOME_EXPIRED_UNDECIDED,
        reason="evidence_backfill" if backfilled else None,
        output_modified=False,
        revision=revision if isinstance(revision, str) and revision else None,
        decided_at=None,
        credential_class=None,
        required_approvals=REQUIRED_APPROVALS,
    )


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


async def _record_run_scoped_evidence(
    factory: async_sessionmaker[AsyncSession],
    *,
    org_id: uuid.UUID,
    claim_id: uuid.UUID,
    run_id: uuid.UUID,
    review_id: str,
    gate_config: Any,
    context_json: Any,
    revision: Any,
    backfilled: bool = False,
) -> bool:
    """Claim the run-scoped marker and append ``hitl.gate_decided``, atomically.

    The run's signed evidence pack collects only ``resource_type="run"`` events,
    so this event makes the expiry visible in the pack (FAR-3152). The claim
    marker UPDATE and the append run in ONE ``background_session`` transaction: the
    marker commits only if the append commits, so a failed append rolls both back
    and the marker stays NULL. At-most-once: a gate already recorded, concurrently
    claimed, or since decided is skipped (nothing written, nothing counted).

    Returns ``True`` only when THIS invocation claimed the marker and wrote the
    event; ``False`` when it was already recorded or the append failed. A failure
    is logged under :data:`EXPIRY_AUDIT_LOG_KEY` and swallowed (fail open) —
    independent of the gate-level event, which is recorded by
    :func:`_record_gate_level_evidence`. ``CancelledError`` always propagates.
    """
    payload = _build_run_scoped_payload(
        review_id=review_id,
        run_id=run_id,
        gate_config=gate_config,
        context_json=context_json,
        revision=revision,
        backfilled=backfilled,
    )
    try:
        async with background_session(org_id, session_factory=factory) as session:
            await set_mutation_row_lock_timeout(session)
            claimed = (await session.execute(_run_scoped_claim_update(org_id, claim_id))).first()
            if claimed is None:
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
    except asyncio.CancelledError:
        raise
    except Exception:
        _log.warning(
            EXPIRY_AUDIT_LOG_KEY,
            extra={
                "org_id": str(org_id),
                "run_id": str(run_id),
                "review_id": review_id,
                "stage": "run_scoped",
            },
            exc_info=True,
        )
        return False


async def _record_gate_level_evidence(
    factory: async_sessionmaker[AsyncSession],
    *,
    org_id: uuid.UUID,
    claim_id: uuid.UUID,
    run_id: uuid.UUID,
    review_id: str,
    cancel_reason: str,
    backfilled: bool = False,
) -> bool:
    """Claim the gate-level marker and append ``hitl.review_expired``, atomically.

    The gate-level event records the expiry on the claim row. Its marker
    (``expiry_gate_event_recorded_at``) is distinct from the run-scoped marker, so
    this record is at-most-once INDEPENDENTLY of the run-scoped one. The claim
    marker UPDATE and the append run in ONE ``background_session`` transaction: a
    failed append rolls both back and the marker stays NULL.

    Returns ``True`` only when THIS invocation claimed the marker and wrote the
    event; ``False`` when it was already recorded or the append failed. A failure
    is logged under :data:`EXPIRY_AUDIT_LOG_KEY` and swallowed (fail open) —
    independent of the run-scoped event, which is recorded by
    :func:`_record_run_scoped_evidence`. ``CancelledError`` always propagates.
    """
    payload = _build_gate_level_payload(
        run_id=run_id,
        review_id=review_id,
        cancel_reason=cancel_reason,
        backfilled=backfilled,
    )
    try:
        async with background_session(org_id, session_factory=factory) as session:
            await set_mutation_row_lock_timeout(session)
            claimed = (await session.execute(_gate_event_claim_update(org_id, claim_id))).first()
            if claimed is None:
                return False
            await append_audit_event(
                session,
                org_id=org_id,
                event_type=EXPIRY_EVENT_TYPE,
                actor_user_id=None,
                resource_type="hitl_claim",
                resource_id=claim_id,
                payload_json=_with_system_actor(payload),
            )
        return True
    except asyncio.CancelledError:
        raise
    except Exception:
        _log.warning(
            EXPIRY_AUDIT_LOG_KEY,
            extra={
                "org_id": str(org_id),
                "run_id": str(run_id),
                "review_id": review_id,
                "stage": "gate_level",
            },
            exc_info=True,
        )
        return False


async def record_review_expiry_outcomes(
    factory: async_sessionmaker[AsyncSession],
    cancelled: Sequence[tuple[uuid.UUID, uuid.UUID]],
) -> int:
    """Append the expiry evidence for each undecided expired gate, once per event.

    Args:
        factory: Session factory for the RLS-scoped read and each claim+append
            transaction.
        cancelled: ``(run_id, org_id)`` pairs collected by
            ``dispatcher_reconcile`` for THIS tick. The list covers every
            terminalizer, so entries whose run was not cancelled for expiry are
            filtered out by the selection predicate.

    Returns:
        The number of gates whose RUN-SCOPED ``hitl.gate_decided`` evidence was
        newly written. The gate-level ``hitl.review_expired`` event is tracked by
        its OWN marker and is deliberately NOT reflected in this count (the two
        records are independent; either can succeed while the other fails).

    Both events are attempted per gate, INDEPENDENTLY: a gate already recorded (by
    a retried tick, a concurrent invocation, or a gate decided since the read) is
    skipped for that event, and a failure of one event is logged under
    :data:`EXPIRY_AUDIT_LOG_KEY` and never suppresses the other. A transient
    failure of one event leaves its marker NULL; the bounded pending re-drive
    (:func:`record_pending_expiry_evidence`, called by every reconcile tick
    independently of this one) then records the missing event once, marked as
    backfilled. Because the two are independent, the other event is still
    recorded here. Never raises for an audit failure — this runs after the
    cancellation has committed. ``CancelledError`` always propagates.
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
            # Two independent, at-most-once records. Each fails open on its own,
            # so a failure of one never suppresses or rolls back the other.
            await _record_gate_level_evidence(
                factory,
                org_id=org_id,
                claim_id=claim_id,
                run_id=run_id,
                review_id=review_id,
                cancel_reason=cancel_reason,
            )
            run_scoped_recorded = await _record_run_scoped_evidence(
                factory,
                org_id=org_id,
                claim_id=claim_id,
                run_id=run_id,
                review_id=review_id,
                gate_config=gate_config,
                context_json=context_json,
                revision=revision,
            )
            if run_scoped_recorded:
                recorded += 1

    return recorded


async def record_pending_expiry_evidence(
    factory: async_sessionmaker[AsyncSession],
    org_id: uuid.UUID,
    limit: int = DEFAULT_PENDING_EXPIRY_REDRIVE_LIMIT,
) -> int:
    """Re-drive expiry evidence for terminal gates whose marker(s) are still NULL.

    FAR-3190: :func:`record_review_expiry_outcomes` is handed only the CURRENT
    tick's terminalized run ids, and a run that has left ``awaiting_human`` is
    never handed to it again -- so a transient append failure in one tick loses
    that event permanently. This re-drive closes the gap: on every dispatcher
    reconcile tick, for each organisation (INDEPENDENT of whether any run
    terminalized this tick), it selects the terminal expiry gates whose
    run-scoped marker OR gate-level marker is still NULL (bounded, oldest first)
    and records only the missing event(s) through the SAME at-most-once,
    failure-isolated helpers.

    A gate already recorded (both markers set) is never re-selected; a gate whose
    single remaining event is recorded now is claimed once and never again. The
    query returns BOTH markers, so only the MISSING recorder is called -- a gate
    with one marker already set never takes a no-op locked UPDATE on it. A
    failure is logged under :data:`EXPIRY_AUDIT_LOG_KEY` and swallowed, exactly
    like the primary path. This NEVER re-opens or alters run state -- it only
    appends evidence and stamps the claim markers.

    Backfilled provenance: every event this re-drive writes is marked as created
    after the fact (the run-scoped payload carries ``reason="evidence_backfill"``
    and the gate-level payload carries ``backfilled: true``) so it does not look
    contemporaneous with the expiry. The normal path never sets these.

    Legacy safety: migration 0378 backfills each marker from the event the old
    code already wrote, before this re-drive can observe the row. A gate that
    expired after FAR-3152 (both events) gets BOTH markers backfilled and is
    skipped. A gate that expired BEFORE FAR-3152 has only the gate-level event:
    its gate-level marker is backfilled and skipped, while its run-scoped marker
    stays NULL, so this re-drive adds that one run-scoped event exactly once,
    marked backfilled.

    Args:
        factory: Session factory for the RLS-scoped read and each claim+append
            transaction.
        org_id: The organisation to re-drive.
        limit: Maximum gates to process this call (default small so the tick
            stays cheap; the remainder drains on later ticks).

    Returns:
        The number of gates whose RUN-SCOPED ``hitl.gate_decided`` evidence was
        newly written (mirrors :func:`record_review_expiry_outcomes`; the
        gate-level event is tracked by its own marker and not counted).

    Never raises for a read or audit failure. ``CancelledError`` always
    propagates.
    """
    if limit <= 0:
        return 0
    try:
        async with background_session(org_id, session_factory=factory) as session:
            result = await session.execute(_pending_expiry_gate_select(org_id, limit))
            gates = list(result.all())
    except asyncio.CancelledError:
        raise
    except Exception:
        # A failed read is loud and swallowed: the cancellations already
        # committed, and the same rows are re-selected on the next tick.
        _log.warning(
            EXPIRY_AUDIT_LOG_KEY,
            extra={"org_id": str(org_id), "limit": limit, "stage": "pending_select"},
            exc_info=True,
        )
        return 0

    recorded = 0
    for (
        claim_id,
        run_id,
        review_id,
        cancel_reason,
        gate_config,
        context_json,
        revision,
        gate_marker,
        run_marker,
    ) in gates:
        # Call ONLY the recorder whose marker is still NULL in this snapshot, so a
        # gate with one marker already set never takes a no-op locked UPDATE on it.
        # The atomic claim inside each helper re-checks the marker under the row
        # lock, so a concurrent writer that sets it between the read and the claim
        # still wins (the helper matches zero rows and writes nothing).
        if gate_marker is None:
            await _record_gate_level_evidence(
                factory,
                org_id=org_id,
                claim_id=claim_id,
                run_id=run_id,
                review_id=review_id,
                cancel_reason=cancel_reason,
                backfilled=True,
            )
        if run_marker is None and await _record_run_scoped_evidence(
            factory,
            org_id=org_id,
            claim_id=claim_id,
            run_id=run_id,
            review_id=review_id,
            gate_config=gate_config,
            context_json=context_json,
            revision=revision,
            backfilled=True,
        ):
            recorded += 1

    if gates:
        # Only log when there was work: a quiet zero-pickup tick is not noise.
        _log.info(
            "cron_helpers.review_expiry_redrive",
            extra={"org_id": str(org_id), "picked_up": len(gates), "recorded": recorded, "limit": limit},
        )
    return recorded
