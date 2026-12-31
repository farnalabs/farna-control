"""HITL gate coalescing (FAR-604 D4) — no duplicate open gate per work item.

The webhook queue coalescing (PR #44) folds repeat deliveries onto a PENDING
run, but a delivery that lands while the previous run is already parked at a
HITL gate mints a SECOND run that executes up to the same gate — the human
then sees multiple open gates for one work item (Housekeeper re-dispatches
every 15 minutes, so the pile grows fast).

:func:`evaluate_gate_coalescing` runs at gate-raise time (executor
``_handle_graph_interrupt``) and decides between:

* **reuse** — an UNDECIDED gate (unclaimed OR claimed, see the CLAIMED gates
  section below) already exists on ANOTHER LIVE run
  (``awaiting_human``/``hitl_parked``) of the same pipeline for the
  same work item (same ``_coalesce_key`` stamp, same gate id) and the gate
  revision (composite digest of ``runs.input_hash`` and a governance-content
  fingerprint of the run's frozen snapshot, so two snapshot rows with identical
  governance content compare equal; FAR-3694) is UNCHANGED:
  the existing gate decides for the work item. The duplicate run does NOT
  raise a gate; the executor terminalises it ``failed``/``executor_superseded``
  (the house supersession code, ``run.superseded`` spec — silent severity, no
  alert).
* **supersede** — an undecided gate exists but the revision CHANGED (the work
  item or its governance snapshot moved on; the old gate reviews obsolete
  state): the old gate is auto-closed
  with a SYSTEM-committed ``rejected`` decision (loudly audited as
  ``hitl.gate_superseded``; a CLAIMED gate is released from its claimant in the
  same write) and the old run — if it was parked — is un-parked
  to ``awaiting_human`` so the existing committed-decision resume machinery
  (dispatcher_reconcile F6a) resumes it, routing it through the gate's reject
  route when one is configured. With no reject route the old run now ENDS
  ``rejected`` with ``error_code='hitl.superseded'`` (FAR-1487 - labelled
  "Superseded by a newer version", never as a human "no"), unless the gate is
  set to ``on_reject: proceed`` (then it continues down the approve path).
  The new run raises its gate fresh.
* **raise** — no open gate for the key (or the run carries no coalesce key,
  e.g. non-webhook triggers): normal gate creation.

Concurrency + isolation (qa pass F2/F3/F9/F12): the whole scan-and-close
sequence is serialised per work item by a transaction-scoped Postgres
advisory lock (so two concurrent duplicate deliveries cannot both
scan-then-supersede), the candidate scan only considers gates of LIVE runs
(never a terminal run's orphaned gate), and on Postgres the work-item key
match is pushed server-side (``jsonb_extract_path_text``) so the bounded
scan stops hauling candidates' full JSONB payloads.

The model does NOT support multiple runs per gate (``uq_hitl_claims_run_gate``
keys gate rows per run), so the "link the new run to the existing gate" shape
is unavailable — reuse = skip the new gate and let the existing one decide.

CLAIMED gates (FAR-2837) — the candidate scan includes undecided gates held by
a human, not only unclaimed ones, because a new delivery for the SAME work
item can move the revision under a reviewer:

* **same revision** — a duplicate delivery of the revision the reviewer is
  already looking at: reuse, exactly as for an unclaimed gate (one gate per
  work item; the duplicate run is skipped and the held gate decides, so there
  is no second gate for the same revision).
* **revision changed** — the reviewer is holding a claim on OBSOLETE work.
  Deliberate decision: SUPERSEDE it, RELEASING the claim (``account_id`` /
  ``claim_token`` cleared) and closing it with a SYSTEM-committed ``rejected``
  decision, then raise the new gate fresh. Leaving it stood would let the
  reviewer approve work the work item has moved past — an approval for a
  revision the run has since left. The supersede is the same loud
  ``hitl.gate_superseded`` audit event as the unclaimed case (with
  ``was_claimed: true`` naming the released claimant), and the old run routes
  through the identical committed-decision resume machinery (reject route, or
  ends ``hitl.superseded``). The guarded UPDATE (``decision IS NULL`` AND the
  claimant unchanged) means a concurrent fresh decision or a claim that
  expired-and-re-armed in the race window is never clobbered — it is skipped.

PARK ≠ DECIDE is preserved in the park sweep; the supersede close-out here is
an explicit system decision on obsolete work, not an expiry action.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any, Literal, cast

from sqlalchemy import func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from farna.core.audit_logger import append_audit_event
from farna.core.hitl_manager.evidence import (
    OUTCOME_SUPERSEDED,
    REASON_GATE_SUPERSEDED,
    REQUIRED_APPROVALS,
    RUN_EVIDENCE_EVENT_TYPE,
    build_run_scoped_gate_evidence_payload,
    gate_label,
    gate_node_id,
    revision_from_gate,
)
from farna.core.hitl_manager.revision import revision_for_snapshot
from farna.db.crud.row_lock import set_mutation_row_lock_timeout
from farna.db.crud.run import (
    COALESCE_CANDIDATE_LIMIT,
    COALESCE_KEY_FIELD,
    get_dialect_name,
    read_coalesce_key,
    unpark_parked_run,
)
from farna.db.models.hitl_claim import HitlClaim
from farna.db.models.pipeline_snapshot import PipelineSnapshot
from farna.db.models.run import AWAITING_HUMAN_STATUS, HITL_PARKED_STATUS, Run

_log = logging.getLogger(__name__)

# Bounded candidate scan: open gates of ONE pipeline are few (an open gate is
# an awaiting human); the cap is the SHARED queue-coalescing bounded-scan
# constant (qa F15 — one owner for the convention).
_GATE_COALESCE_CANDIDATE_LIMIT = COALESCE_CANDIDATE_LIMIT

CoalesceOutcome = Literal["raise", "reuse"]

_SUPERSEDE_REASON = "superseded_by_newer_payload (FAR-604 D4 gate coalescing)"
# Public alias: the executor finalize (FAR-1487) matches a committed
# ``hitl_claims.decision_payload.reason`` against it to label supersede-driven
# system rejections ``hitl.superseded`` instead of ``hitl.rejected``.
SUPERSEDE_REASON = _SUPERSEDE_REASON

# Statuses whose open gates are legitimate reuse candidates (qa F3): a
# terminal run's open gate is orphaned — the run will never resume to act on
# a decision made through it — so it must never decide for a fresh delivery.
_LIVE_RUN_STATUSES = (AWAITING_HUMAN_STATUS, HITL_PARKED_STATUS)


def _coalesce_lock_key(org_id: uuid.UUID, pipeline_id: uuid.UUID, review_id: str, entity_key: str) -> str:
    """The advisory-lock key naming one work item's coalescing decision."""
    return f"{org_id}:{pipeline_id}:{review_id}:{entity_key}"


async def _serialise_coalesce_scan(session: AsyncSession, lock_key: str) -> None:
    """Take the per-work-item coalescing advisory lock (qa F2).

    ``pg_advisory_xact_lock`` is transaction-scoped (released at COMMIT/
    ROLLBACK — never leaked by an early return or an exception) and the
    key is hashed by ``hashtext`` inside the engine. Two concurrent duplicate
    deliveries for the same work item serialise here: the second cannot run
    its candidate scan while the first is between the scan and the supersede
    close-out, so the "both saw an open gate, both closed it" / "reuse issued
    against a gate being closed" interleavings are impossible.

    Postgres-only (advisory locks are a Postgres feature); other backends
    rely on their own serialisation (SQLite is single-writer).
    """
    if await get_dialect_name(session) != "postgresql":
        return
    await session.execute(text("SELECT pg_advisory_xact_lock(hashtext(:key))"), {"key": lock_key})


def _first_matching_claim(
    candidate_rows: Sequence[Any],
    *,
    dialect_postgres: bool,
    entity_key: str,
) -> HitlClaim | None:
    for row in candidate_rows:
        if not dialect_postgres and read_coalesce_key(row[1]) != entity_key:
            continue
        return cast(HitlClaim, row[0])
    return None


async def evaluate_gate_coalescing(
    session: AsyncSession,
    *,
    run_id: uuid.UUID,
    review_id: str,
    pipeline_id: uuid.UUID,
    org_id: uuid.UUID,
) -> CoalesceOutcome:
    """Decide raise-vs-reuse-vs-supersede for a run reaching its HITL gate.

    Runs INSIDE the caller's transaction (the executor's gate-raise session,
    RLS org context set by the caller). Side effects only ever happen on the
    ``supersede`` path (old gate closed + old run un-parked); ``reuse`` and
    ``raise`` are pure reads plus audit events.

    That supersede path writes TWO records with DIFFERENT failure contracts
    (FAR-3152):

    * the RUN-SCOPED evidence append (the ``resource_type="run"`` pack event
      for the system ``rejected`` decision) is FAIL-CLOSED. It rides this same
      transaction and raises on failure, so the supersede is either committed
      with its evidence in the old run's signed pack, or the whole decision
      write rolls back. It can never be recorded half-way.
    * the GATE-LEVEL audit append (``hitl.gate_superseded`` on the claim) is
      still FAIL-OPEN. A lost audit line must never block the gate raise, so
      the failure is logged and swallowed.

    Returns ``"reuse"`` when the caller must NOT create a gate for *run_id*
    (the existing open gate decides; the executor terminalises the duplicate
    run), ``"raise"`` when the caller proceeds with normal gate creation.
    """
    # FAR-1610 lock bound: the supersede path takes the hot ``runs`` row lock
    # (``unpark_parked_run``) — and the per-work-item advisory lock below — in
    # the caller's transaction. Issue the transaction-scoped bound FIRST, in
    # the caller's transaction, before any lock, so a contended row surfaces as
    # a bounded 55P03 (visible through the executor's interrupt error handling)
    # rather than an unbounded wait. The shared ``unpark_parked_run`` stays
    # unbounded — FAR-1601.
    await set_mutation_row_lock_timeout(session)
    payload_row = (
        await session.execute(
            select(Run.input_payload).where(
                Run.id == run_id,
                Run.organisation_id == org_id,
            )
        )
    ).first()
    if payload_row is None:
        return "raise"
    entity_key = read_coalesce_key(payload_row[0])
    if not entity_key:
        # Non-webhook (or replay) runs carry no coalesce key — never coalesced.
        # Return BEFORE resolving the frozen snapshot/revision: a key-less run
        # has no coalescing decision to make, so the snapshot read and revision
        # fingerprint are pointless work on this hot path.
        return "raise"

    # Only a coalesce-key-bearing run needs the governance revision. Join the
    # run's frozen snapshot and bind both rows to the caller's organisation;
    # a missing run or snapshot row leaves nothing to compare, so raise fresh.
    run_row = (
        await session.execute(
            select(Run.input_hash, PipelineSnapshot)
            .join(PipelineSnapshot, PipelineSnapshot.id == Run.snapshot_id)
            .where(
                Run.id == run_id,
                Run.organisation_id == org_id,
                PipelineSnapshot.organisation_id == org_id,
            )
        )
    ).first()
    if run_row is None:
        return "raise"
    run_hash, run_snapshot = run_row[0], run_row[1]
    run_revision = revision_for_snapshot(run_hash, run_snapshot)

    # qa F2: concurrent duplicate deliveries for this work item serialise
    # before any of them scans (the lock lives to transaction end).
    await _serialise_coalesce_scan(session, _coalesce_lock_key(org_id, pipeline_id, review_id, entity_key))

    dialect_postgres = await get_dialect_name(session) == "postgresql"
    columns: list[Any] = [HitlClaim]
    if not dialect_postgres:
        # Non-Postgres backends have no server-side JSON path filter: the
        # key match happens client-side over the bounded scan, so the
        # candidates' payloads must be hauled (and compared) here.
        columns.append(Run.input_payload)
    stmt = (
        select(*columns)
        .join(Run, Run.id == HitlClaim.run_id)
        .where(
            HitlClaim.pipeline_id == pipeline_id,
            HitlClaim.organisation_id == org_id,
            HitlClaim.review_id == review_id,
            HitlClaim.decision.is_(None),
            # FAR-2837: undecided CLAIMED gates are candidates too (not only
            # unclaimed ones). A held gate whose revision changed must be
            # superseded deliberately (claim released) so a human is never left
            # reviewing obsolete work; a held gate on the SAME revision is
            # reused. See the module docstring "CLAIMED gates" section.
            HitlClaim.run_id != run_id,
            Run.cancellation_requested.is_(False),
            # qa F3: only gates of LIVE runs are reuse candidates — a
            # terminal run's open gate is orphaned and decides for nobody.
            Run.status.in_(_LIVE_RUN_STATUSES),
        )
        .order_by(HitlClaim.created_at.asc())
        .limit(_GATE_COALESCE_CANDIDATE_LIMIT)
    )
    if dialect_postgres:
        # qa F9: push the work-item key filter server-side so the bounded
        # scan never loads candidates' full input_payload JSONB.
        stmt = stmt.where(func.jsonb_extract_path_text(Run.input_payload, COALESCE_KEY_FIELD) == entity_key)
    candidate_rows = (await session.execute(stmt)).all()
    old_claim = _first_matching_claim(candidate_rows, dialect_postgres=dialect_postgres, entity_key=entity_key)
    if old_claim is None:
        return "raise"

    if run_revision is not None and old_claim.revision == run_revision:
        # Unchanged composite revision — the existing gate decides for the
        # work item; the duplicate run is skipped (terminalised superseded by
        # the caller). A CLAIMED gate on the SAME revision reuses too: one gate
        # per work item, so a duplicate delivery of the revision a human already
        # holds never raises a second gate (FAR-2837). A NULL/missing revision
        # on either side never compares equal (fail closed: supersede).
        _log.warning(
            "hitl_coalesce.reused run=%s gate=%s existing_claim=%s existing_run=%s key=%s",
            run_id,
            review_id,
            old_claim.id,
            old_claim.run_id,
            entity_key,
        )
        await _audit(
            session,
            org_id,
            "hitl.gate_coalesced",
            old_claim.id,
            {
                "pipeline_run_id": str(run_id),
                "node_id": review_id,
                "reused_claim_id": str(old_claim.id),
                "reused_run_id": str(old_claim.run_id),
                "coalesce_key": entity_key,
            },
        )
        return "reuse"

    # Changed revision — supersede: close the old gate with a SYSTEM-committed
    # rejection (guarded re-validation against a concurrent decide/claim) and
    # un-park the old run so the committed-decision resume machinery resumes
    # it: it routes through the gate's reject route when one is configured;
    # with no reject route it ENDS ``rejected`` / ``hitl.superseded`` (FAR-1487;
    # the executor finalize detects the supersede via this decision's
    # ``decision_payload.reason`` and the absence of an account), unless the
    # gate is explicitly ``on_reject: proceed``. Then raise fresh.
    #
    # FAR-2837: a CLAIMED-but-undecided gate is superseded too, RELEASING the
    # claimant (account_id / claim_token / claimed_at cleared) — the reviewer
    # holds a claim on obsolete work the work item has moved past, so leaving
    # it stood would let them approve a stale revision. The guard pins BOTH
    # ``decision IS NULL`` and the claimant whose claim we are releasing, so a
    # concurrent fresh decision, or a claim that expired and re-armed into a
    # different account in the race window, is skipped rather than clobbered.
    now = datetime.now(UTC)
    claimed_by = old_claim.account_id
    supersede_values: dict[str, Any] = {
        "decision": "rejected",
        "decision_at": now,
        "decision_payload": {"action": "rejected", "review_id": review_id, "reason": _SUPERSEDE_REASON},
        "account_id": None,
        "claim_token": None,
        "expires_at": now,
    }
    if claimed_by is not None:
        # Release the claim so the obsolete gate is not left held by a human.
        supersede_values["claimed_at"] = None
    claim_guard = HitlClaim.account_id == claimed_by if claimed_by is not None else HitlClaim.account_id.is_(None)
    superseded = await session.execute(
        update(HitlClaim)
        .where(
            HitlClaim.id == old_claim.id,
            HitlClaim.organisation_id == org_id,
            HitlClaim.decision.is_(None),
            claim_guard,
        )
        .values(**supersede_values)
    )
    if superseded.rowcount:  # type: ignore[attr-defined]  # ORM update Result exposes rowcount at runtime
        # Shared un-park transition (qa F15) — same helper the decision path
        # (HITLManager._decide) uses, guarded to parked runs only.
        await unpark_parked_run(session, run_id=old_claim.run_id, org_id=org_id)
        _log.warning(
            "hitl_coalesce.superseded old_claim=%s old_run=%s new_run=%s gate=%s key=%s was_claimed=%s",
            old_claim.id,
            old_claim.run_id,
            run_id,
            review_id,
            entity_key,
            claimed_by is not None,
        )
        audit_payload: dict[str, Any] = {
            "pipeline_run_id": str(old_claim.run_id),
            "node_id": review_id,
            "superseded_by_run_id": str(run_id),
            "coalesce_key": entity_key,
            "reason": _SUPERSEDE_REASON,
            "was_claimed": claimed_by is not None,
        }
        if claimed_by is not None:
            audit_payload["released_claimant"] = str(claimed_by)
        # FAR-3152: the run-scoped evidence of the supersede decision. Fail
        # CLOSED (unlike the fail-open gate-level audit below): the supersede is
        # a real decision on the old claim row, so it must not be recorded with
        # no evidence in that run's signed pack. Appended in the same
        # transaction as the decision write, so a failure rolls the whole
        # supersede back.
        await _append_run_scoped_supersede_evidence(
            session,
            org_id=org_id,
            old_claim=old_claim,
            decided_at=now,
        )
        await _audit(
            session,
            org_id,
            "hitl.gate_superseded",
            old_claim.id,
            audit_payload,
        )
    else:
        # A concurrent decision landed, or a claimant took / re-armed the gate
        # between the scan and the close-out — leave it to that decision + the
        # claim TTL; raise the new gate fresh.
        _log.info(
            "hitl_coalesce.supersede_skipped old_claim=%s new_run=%s gate=%s",
            old_claim.id,
            run_id,
            review_id,
        )
    return "raise"


async def _append_run_scoped_supersede_evidence(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    old_claim: HitlClaim,
    decided_at: datetime,
) -> None:
    """Append the run-scoped supersede evidence, FAIL-CLOSED (FAR-3152).

    The supersede close-out writes a SYSTEM ``rejected`` decision directly on the
    claim row, bypassing :meth:`HITLManager._log_audit_and_deliver`, so the run's
    signed evidence pack (which collects only ``resource_type="run"`` events)
    would otherwise carry nothing for it. This appends the run-scoped
    ``hitl.gate_decided`` event with ``decision="rejected"`` (the row's value),
    ``outcome="superseded"`` and ``reason="gate_superseded"``, scoped to the old
    claim's OWN run.

    It rides the caller's transaction (the same one that wrote the decision) and
    raises on failure, so a supersede is either recorded with its evidence or
    rolled back -- never half-recorded.
    """
    payload = build_run_scoped_gate_evidence_payload(
        review_id=str(old_claim.review_id),
        run_id=str(old_claim.run_id),
        node_id=gate_node_id(old_claim),
        gate_label=gate_label(old_claim),
        decision="rejected",
        outcome=OUTCOME_SUPERSEDED,
        reason=REASON_GATE_SUPERSEDED,
        output_modified=False,
        revision=revision_from_gate(old_claim),
        decided_at=decided_at.isoformat(),
        credential_class=None,
        required_approvals=REQUIRED_APPROVALS,
    )
    await append_audit_event(
        session,
        org_id=org_id,
        event_type=RUN_EVIDENCE_EVENT_TYPE,
        resource_type="run",
        resource_id=old_claim.run_id,
        payload_json=payload,
    )


async def _audit(
    session: AsyncSession,
    org_id: uuid.UUID,
    event_type: str,
    claim_id: uuid.UUID,
    payload: dict[str, Any],
) -> None:
    """Best-effort audit append (fail-open — never blocks the gate raise)."""
    try:
        await append_audit_event(
            session,
            org_id=org_id,
            event_type=event_type,
            resource_type="hitl_claim",
            resource_id=claim_id,
            payload_json=payload,
        )
    except Exception:
        _log.warning("hitl_coalesce.audit_failed event=%s claim=%s", event_type, claim_id)
