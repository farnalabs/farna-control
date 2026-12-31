"""HITLManager — atomic claim, approve, reject, deliver_manual, and expiry for HITL gates.

Each pipeline run that reaches a HITL gate edge creates one `hitl_claims` row.
The claim lifecycle:

  unclaimed (claimed_by IS NULL)
      ↓  claim()
  claimed  (claimed_by set, claim_token set, expires_at set)
      ↓  approve(), reject(), or deliver_manual()
  decided  (decision set, claim released)

``deliver_manual`` is similar to approve but the reviewer supplies the output
directly instead of accepting the agent's output. The manually-supplied output
is validated and passed through to the pipeline on resume.

Claim expiry resets a held claim back to unclaimed when `expires_at < NOW()`.

`human_only` enforcement is the responsibility of the ViewModel / API layer.
HITLManager records decisions but does not block them based on the flag.

v1 upgrade: claim_token is now a short-lived JWT (15-min TTL) scoped to
run_id + review_id + client_id, signed with SECRET_KEY. Opaque tokens from the
alpha are still accepted for backwards compatibility.
"""

from __future__ import annotations

import asyncio
import json
import logging
import secrets
import uuid
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, NoReturn, cast

from jwt import ExpiredSignatureError
from jwt import InvalidTokenError as JWTError
from sqlalchemy import Update, and_, func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from farna.auth.jwt import create_claim_token as _create_claim_jwt
from farna.auth.jwt import decode_claim_token as _decode_claim_jwt
from farna.core.audit_logger import append_audit_event
from farna.core.hitl_manager.evidence import (
    OUTCOME_APPROVED,
    OUTCOME_DELIVER_MANUAL,
    OUTCOME_MANUAL_OUTPUT_SUBMITTED,
    OUTCOME_REJECTED,
    REQUIRED_APPROVALS,
    RUN_EVIDENCE_EVENT_TYPE,
    gate_decision_evidence_payload,
    resolve_actor_display_name,
)
from farna.core.hitl_manager.revision import revision_for_snapshot
from farna.core.hitl_manager.sweep_alarm import maybe_alarm_approve_sweep
from farna.credential_redaction import scrub_credentials
from farna.db.crud.row_lock import set_mutation_row_lock_timeout
from farna.db.crud.run import unpark_parked_run
from farna.db.crud.team_scope import account_team_scope_clause
from farna.db.models.hitl_claim import HitlClaim
from farna.db.models.pipeline import Pipeline
from farna.db.models.pipeline_snapshot import PipelineSnapshot
from farna.db.models.run import Run
from farna.db.models.team_membership import TeamMembership
from farna.lifecycle import HITL_ACTIONABLE_RUN_STATUSES, HITL_CLAIMABLE_RUN_STATUSES, TERMINAL_STATUSES
from farna.otel_bridge.export import (
    record_hitl_claim_token,
    record_hitl_review,
    record_hitl_review_time,
    set_hitl_reviews_active,
)
from farna.settings import HITL_CLAIM_TTL_SECONDS

if TYPE_CHECKING:
    from farna.core.pipeline_engine.hitl_context import HitlReviewContext

_log = logging.getLogger(__name__)

# Team roles allowed to claim a team-scoped HITL gate. A ``viewer`` membership
# grants read-only visibility — claiming (and therefore approving/rejecting) a
# team gate is a decision action, so it is restricted to members whose team
# role is ``runner`` or ``operator`` (mirroring the org-level ``hitl.claim``
# permission, which is runner-scoped).
_TEAM_CLAIM_ROLES: tuple[str, ...] = ("runner", "operator")

# Explicit overdue-threshold default (FAR-602). A gate config that lacks
# ``overdue_threshold_minutes`` flows as ``None`` today: the interrupt payload
# (``node_runner.make_hitl_review_node``) carries ``hitl_config.get(...)`` and
# the awaiting-human event reaches the UI without a threshold. The backend's
# overdue tooling in THIS module (``list_overdue``/``count_overdue``) has
# always used 30 minutes as its bare-literal default — named here so the
# default has a single explicit owner instead of a magic number.
DEFAULT_OVERDUE_THRESHOLD_MINUTES: int = 30

# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

__all__: tuple[str, ...] = (
    "AlreadyClaimedError",
    "ClaimTokenExpiredError",
    "ClaimTokenInvalidError",
    "DecisionPayloadError",
    "GateAlreadyDecidedError",
    "GateNotFoundError",
    "GateVanishedError",
    "HITLError",
    "HITLManager",
    "NotTeamMemberError",
    "RunNotAwaitingError",
)

# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------


class HITLError(Exception):
    """Base exception for all HITL manager errors."""


class GateNotFoundError(HITLError, KeyError):
    def __init__(self, run_id: uuid.UUID, review_id: str) -> None:
        super().__init__(f"run={run_id} gate={review_id}")
        self.run_id = run_id
        self.review_id = review_id


class AlreadyClaimedError(HITLError, RuntimeError):
    def __init__(self, run_id: uuid.UUID, review_id: str) -> None:
        super().__init__(f"Gate {review_id!r} on run {run_id} is already claimed")
        self.run_id = run_id
        self.review_id = review_id


class ClaimTokenInvalidError(HITLError, PermissionError):
    def __init__(self) -> None:
        super().__init__("claim_token is invalid")


class ClaimTokenExpiredError(HITLError, PermissionError):
    def __init__(self) -> None:
        super().__init__("claim_token has expired")


class GateAlreadyDecidedError(HITLError, RuntimeError):
    def __init__(self, run_id: uuid.UUID, review_id: str) -> None:
        super().__init__(f"Gate {review_id!r} on run {run_id} already has a decision")


class NotTeamMemberError(HITLError, PermissionError):
    def __init__(self, run_id: uuid.UUID, review_id: str, team_id: uuid.UUID, user_id: uuid.UUID) -> None:
        super().__init__(f"User {user_id} is not a member of team {team_id} required by gate {review_id!r} on run {run_id}")
        self.run_id = run_id
        self.review_id = review_id
        self.team_id = team_id
        self.user_id = user_id


class RunNotAwaitingError(HITLError, RuntimeError):
    """The gate's run is not in a claimable status, so it cannot be claimed.

    Claiming a gate on a terminal (or still-executing) run would flip that run
    to ``claimed`` via the claim route's ``update_run_status`` -- corrupting a
    finished run. FAR-612. A run already in ``claimed`` status is claimable
    only when the existing gate claim is held by the SAME account (the
    FAR-686 re-claim/token-recovery arm); every other claimant keeps the
    strict guard.
    """

    def __init__(self, run_id: uuid.UUID, status: str) -> None:
        super().__init__(f"Run {run_id} is not awaiting a human decision (status: {status})")
        self.run_id = run_id
        self.status = status


class GateVanishedError(HITLError, RuntimeError):
    """Claim acquired/decided but the gate row disappeared before we could read it."""

    def __init__(self, run_id: uuid.UUID, review_id: str, operation: str) -> None:
        super().__init__(f"Gate {review_id!r} on run {run_id} {operation} but row vanished")


class DecisionPayloadError(HITLError, ValueError):
    """The decision payload failed shape/size validation at write time."""

    def __init__(self, detail: str) -> None:
        super().__init__(detail)


# ---------------------------------------------------------------------------
# Service
# ---------------------------------------------------------------------------

_TOKEN_BYTES = 32
# FAR-1257: the claim-TTL constant is owned by ``farna.settings`` — a near-leaf
# module BOTH ``core`` and ``db`` may import — because ``db.crud.hitl_review_config``
# composes the instance default review window from it (import-linter contract
# ``db-does-not-import-core``). Deriving the minutes from the shared seconds
# value keeps ``expires_at`` and the fire-time window on ONE source.
_DEFAULT_EXPIRY_MINUTES = HITL_CLAIM_TTL_SECONDS // 60
#: The claim-TTL component of the default HITL review window, in seconds
#: (re-exported from ``settings`` so core callers keep one obvious import).
DEFAULT_EXPIRY_SECONDS = HITL_CLAIM_TTL_SECONDS
_DECISION_APPROVED = "approved"
_DECISION_REJECTED = "rejected"
_DECISION_DELIVER_MANUAL = "deliver_manual"
_APPROVAL_EQUIVALENT_DECISIONS = frozenset({_DECISION_APPROVED, _DECISION_DELIVER_MANUAL})
# Bounded decision payload at write (B1): refuse payloads over this size with a
# clear 422 instead of silently truncating a human's manual output.
_DECISION_PAYLOAD_MAX_BYTES = 256 * 1024
# OBS-02: sentinel for credentials scrubbed out of durable HITL JSONB columns
# (gate briefing + persisted decision payload). Matches the HITL context
# redaction sentinel so an already-scrubbed briefing is idempotent.
_HITL_DURABLE_REDACTED = "<redacted>"


class HITLManager:
    """Service for HITL gate state management. Stateless — pass a session each call.

    If a ``secret_key`` is provided, ``claim()`` generates a short-lived JWT
    (purpose=claim_token) instead of an opaque random string.  Approve/reject
    first try JWT validation and fall back to opaque token comparison for
    backwards compatibility.
    """

    def __init__(self, secret_key: str = "") -> None:  # nosec B107 — empty default disables JWT claim tokens (opaque tokens used instead); real key is injected at runtime
        self._secret_key = secret_key

    # ------------------------------------------------------------------
    # Gate creation
    # ------------------------------------------------------------------

    async def create_gate(
        self,
        session: AsyncSession,
        *,
        run_id: uuid.UUID,
        review_id: str,
        pipeline_id: uuid.UUID,
        org_id: uuid.UUID,
        required_team_id: uuid.UUID | None = None,
        context_json: HitlReviewContext | dict[str, Any] | None = None,
        gate_config_json: dict[str, Any] | None = None,
        terminalize_at: datetime | None = None,
        revision: str | None = None,
    ) -> HitlClaim:
        """Insert a new unclaimed gate row. Idempotent if called again for same key.

        ``context_json`` (FAR-613) is the fire-time decision briefing captured
        by the executor's interrupt handler - the resolved gate description,
        condition, trigger kind, source node, bounded artifact excerpts, and
        the raising output's reason. Typed by
        ``hitl_context.HitlReviewContext`` (FAR-688); open dicts are accepted
        for legacy/foreign callers. Persisted on the claim row so the
        reviewer's briefing reflects the graph state at FIRE time. An
        idempotent re-entry (existing row) leaves the original context
        untouched - a replay must never overwrite the first fire's briefing.

        ``gate_config_json`` (FAR-634) is the resolved ``hitl_review_config``
        stamped by the executor at fire time so the human_only resolver reads
        it in one claim-row lookup instead of the snapshot/live walk (legacy
        rows without a stamp keep the walk as fallback). Same idempotent
        contract as ``context_json``: a replay never overwrites the first
        fire's stamp.

        ``terminalize_at`` (FAR-1257) is the ABSOLUTE deadline the
        dispatcher_reconcile terminalizer collects this run at, stamped once
        from the resolved review window (pipeline override > org default >
        instance/env default). It is deliberately separate from
        ``expires_at`` (the claim TTL, which the claim-expiry job resets on
        every claim) — overloading ``expires_at`` would make the
        terminalization deadline move whenever a claim is re-armed. ``None``
        (the default, and every legacy row) keeps the legacy
        ``expires_at + grace`` fallback in the sweep. Same idempotent
        contract: a replay never restamps the first fire's deadline.

        ``revision`` (FAR-2837, FAR-3694) is the governance revision this gate
        is raised for and its approval is bound to — the composite digest of
        the run's ``input_hash`` and the governance-content fingerprint of its
        frozen snapshot, computed by the shared ``revision_for_snapshot``.
        It is stamped here so gate coalescing and the resume path can compare
        the same value. When not supplied the run and snapshot rows are read;
        a missing row leaves it ``None``, which the resume check treats as
        "cannot validate" and skips rather than fabricating a revision. The
        explicit ``revision`` parameter is an internal/test seam; no production
        caller passes it. Same idempotent contract: a replay never restamps the
        first fire's revision.
        """
        # Check for existing row first (unique constraint: run_id + review_id).
        # Race: a concurrent caller may insert between our check and flush.
        # Handle IntegrityError gracefully by fetching the existing row.
        existing = await self._get(session, run_id=run_id, review_id=review_id, org_id=org_id)
        if existing is not None:
            return existing
        revision = await self._resolve_gate_revision(session, run_id=run_id, org_id=org_id, explicit=revision)
        # OBS-02: both JSONB briefing columns are durable sinks. The executor
        # build path scrubs its fields, but ``create_gate`` accepts raw dicts
        # from other callers, so scrub again at the write boundary (idempotent:
        # already-masked values are left untouched). The same scrubbed values
        # feed the email-alert dispatch below so a raw briefing/label cannot
        # leak through the outbound notification either.
        scrubbed_context = self._scrub_durable_json(context_json)
        scrubbed_config = self._scrub_durable_json(gate_config_json)
        gate = HitlClaim(
            organisation_id=org_id,
            run_id=run_id,
            review_id=review_id,
            pipeline_id=pipeline_id,
            required_team_id=required_team_id,
            expires_at=datetime.now(UTC) + timedelta(minutes=_DEFAULT_EXPIRY_MINUTES),
            terminalize_at=terminalize_at,
            context_json=scrubbed_context,
            gate_config_json=scrubbed_config,
            revision=revision,
        )
        session.add(gate)
        try:
            async with session.begin_nested():
                await session.flush()
        except IntegrityError:
            existing = await self._get(session, run_id=run_id, review_id=review_id, org_id=org_id)
            if existing is None:
                raise RuntimeError(f"Concurrent gate creation lost race for run={run_id} gate={review_id}") from None
            return existing
        # FAR-602: the gate just fired — fire-and-forget the user-configurable
        # email alerts. Scheduling must never delay the interrupt (pure task
        # creation) nor break it (any failure is logged, never raised); the
        # background task opens its OWN session because this one belongs to
        # the interrupt transaction. Only the fresh-insert path dispatches:
        # the idempotent re-entry path above is a replay, not a new gate.
        # Lazy import to avoid circular dependency:
        # hitl_manager -> hitl_email_alerts -> pipeline_engine -> executor -> hitl_manager
        from farna.core import hitl_email_alerts

        try:
            hitl_email_alerts.schedule_hitl_email_dispatch(
                org_id=org_id,
                pipeline_id=pipeline_id,
                run_id=run_id,
                gate_label=(scrubbed_config or {}).get("label") or review_id,
                briefing=scrubbed_context,
            )
        except Exception as exc:
            # schedule_hitl_email_dispatch is no-throw by contract; this guard
            # keeps a scheduling defect from ever breaking gate creation.
            _log.warning(
                "hitl_manager.gate_email_schedule_failed: %s",
                exc,
                extra={"run_id": str(run_id), "review_id": review_id, "org_id": str(org_id)},
            )
        # FAR-2704: the gate has FIRED and is awaiting a human. Emitted only on
        # the fresh-insert path (every early return above is an idempotent
        # replay, which must not double count).
        metric_name = await self._pipeline_name_for_metrics(session, pipeline_id=pipeline_id, org_id=org_id)
        record_hitl_review(pipeline_name=metric_name, hitl_status="reached")
        await self.sync_active_gauge(session, org_id=org_id, pipeline_id=pipeline_id, pipeline_name=metric_name)
        return gate

    async def sync_active_gauge(
        self,
        session: AsyncSession,
        *,
        org_id: uuid.UUID,
        pipeline_id: uuid.UUID,
        pipeline_name: str | None = None,
    ) -> None:
        """Publish the pending-gates gauge from a DATABASE count (FAR-2704).

        The gauge is an absolute level, not a process-local counter: a gate is
        "awaiting a human" while it is undecided and its run is not terminal.
        Deriving it from the database at each transition means every process
        publishes the same count, and an expired review, a supersede and a run
        cancellation all bring it back down instead of leaking a +1 forever.
        Failure-isolated: a metrics problem never blocks a transition.
        """
        try:
            name = pipeline_name or await self._pipeline_name_for_metrics(session, pipeline_id=pipeline_id, org_id=org_id)
            result = await session.execute(
                select(func.count())
                .select_from(HitlClaim)
                .join(Run, Run.id == HitlClaim.run_id)
                .where(
                    HitlClaim.organisation_id == org_id,
                    HitlClaim.pipeline_id == pipeline_id,
                    HitlClaim.decision.is_(None),
                    Run.status.not_in(TERMINAL_STATUSES),
                )
            )
            set_hitl_reviews_active(pipeline_name=name, active=int(result.scalar_one() or 0))
        except asyncio.CancelledError:
            raise
        except Exception:
            _log.debug(
                "hitl_manager.active_gauge_refresh_failed",
                extra={"pipeline_id": str(pipeline_id)},
                exc_info=True,
            )

    @staticmethod
    async def _pipeline_name_for_metrics(session: AsyncSession, *, pipeline_id: uuid.UUID, org_id: uuid.UUID) -> str:
        """Best-effort ``pipeline_name`` for metric labels (never raises).

        The dashboards group HITL panels by ``pipeline_name``; the claim row
        carries only ``pipeline_id``. A failed lookup degrades the label to
        ``"unknown"`` (honest) rather than dropping the sample.
        """
        try:
            result = await session.execute(
                select(Pipeline.name).where(
                    Pipeline.id == pipeline_id,
                    Pipeline.organisation_id == org_id,
                )
            )
            name = result.scalar_one_or_none()
            return name or "unknown"
        except asyncio.CancelledError:
            raise
        except Exception:
            _log.debug(
                "hitl_manager.metric_pipeline_name_lookup_failed",
                extra={"pipeline_id": str(pipeline_id)},
                exc_info=True,
            )
            return "unknown"

    # ------------------------------------------------------------------
    # Claim (atomic)
    # ------------------------------------------------------------------

    async def claim(
        self,
        session: AsyncSession,
        *,
        run_id: uuid.UUID,
        review_id: str,
        org_id: uuid.UUID,
        claimant_id: uuid.UUID,
        expiry_minutes: int = _DEFAULT_EXPIRY_MINUTES,
        client_type: str | None = None,
    ) -> HitlClaim:
        """Atomically claim the gate.  Raises AlreadyClaimedError if held.

        If ``secret_key`` was provided at construction, the claim token is
        a signed JWT scoped to (run_id, review_id, claimant_id).  Otherwise
        an opaque random string is used (alpha backwards compat).

        If the gate has a ``required_team_id``, the claimant must be a
        member of that team, otherwise ``NotTeamMemberError`` is raised.

        ``client_type`` (FAR-611) is the caller's credential kind —
        ``"browser"`` (JWT login), ``"api_key"`` (mk_ key), or ``"mcp"``
        (MCP transport) — recorded on the ``hitl_claimed`` audit event so
        a sweep is attributable by client surface. Internal callers that
        cannot know the client omit it (the audit payload then carries no
        ``client_type`` key).
        """
        if expiry_minutes <= 0:
            raise HITLError(f"expiry_minutes must be positive, got {expiry_minutes}")

        # FAR-1610 lock bound: a claim is a REQUEST path, and this method's
        # first lock is either the team-scope ``FOR UPDATE`` below or the claim
        # UPDATE. Issue the transaction-scoped bound BEFORE either, in the
        # caller's transaction — it also covers the caller's subsequent
        # ``transition_run`` (runs row) write in the SAME transaction
        # (``api.routes.hitl.claim_review``), whose caller-side bound lives here
        # because the shared ``transition_run`` stays unbounded (FAR-1601). A
        # contended row surfaces as a bounded 55P03 the route maps to a visible
        # error, never an unbounded wait.
        await set_mutation_row_lock_timeout(session)

        now = datetime.now(UTC)

        # Pre-check: gate must exist, not already decided, and claimant must
        # be a team member if the gate is team-scoped.
        gate_check = await self._get(session, run_id=run_id, review_id=review_id, org_id=org_id)
        if gate_check is None:
            raise GateNotFoundError(run_id, review_id)
        # Same-account re-claim (FAR-686): a reviewer who reloaded the page
        # lost their claim token (it lives only in frontend state). Allow the
        # SAME account to re-claim (re-issuing a fresh token); raise only when
        # ANOTHER account holds the claim.
        same_account_reclaim = self._validate_claimable(gate_check, claimant_id)
        # FAR-612: the run itself must be waiting for a human (or parked on a
        # human decision); the status guard and its FAR-645/FAR-686 arms live
        # in _load_run_for_gate.
        await self._load_run_for_gate(
            session,
            run_id=run_id,
            review_id=review_id,
            org_id=org_id,
            same_account_reclaim=same_account_reclaim,
        )
        # FAR-612/FAR-602 team-scope: lock the gate row, re-check its
        # decision/claim state under the lock, then verify team membership.
        await self._assert_team_member_for_claim(
            session,
            gate_check=gate_check,
            run_id=run_id,
            review_id=review_id,
            org_id=org_id,
            claimant_id=claimant_id,
        )

        # Generate token — JWT if we have a secret_key, else opaque
        token = _create_claim_jwt(str(claimant_id), self._secret_key, run_id=str(run_id), review_id=review_id, client_id=str(claimant_id), expiry_minutes=expiry_minutes) if self._secret_key else secrets.token_urlsafe(_TOKEN_BYTES)

        # FAR-645: the run-status guard is folded INTO the atomic UPDATE via
        # the EXISTS predicate below. The pre-check SELECT above is only a
        # fast-fail for the specific error: between it and this write the run
        # can go terminal, and a gate-columns-only WHERE would still claim —
        # leaving a claimed gate stranded on a terminal run (invisible +
        # expiring). The EXISTS makes the refusal atomic with the claim.
        stmt = (
            update(HitlClaim)
            .where(
                HitlClaim.run_id == run_id,
                HitlClaim.review_id == review_id,
                HitlClaim.organisation_id == org_id,
                # Unclaimed OR held by the same account (re-claim re-issues a
                # fresh token and resets the overdue-notification clock — the
                # claimed_at restart is accepted).
                or_(HitlClaim.account_id.is_(None), HitlClaim.account_id == claimant_id),
                HitlClaim.decision.is_(None),
                select(Run.id)
                .where(
                    Run.id == run_id,
                    Run.organisation_id == org_id,
                    or_(
                        # FAR-645: fresh claims require a claimable run status.
                        Run.status.in_(HITL_CLAIMABLE_RUN_STATUSES),
                        # FAR-686: a same-account re-claim targets a run the
                        # claim itself flipped to "claimed" (the claim route's
                        # update_run_status). Allowed atomically only while the
                        # gate row is still held by this caller — the outer
                        # account guard carries the same predicate.
                        and_(Run.status == "claimed", HitlClaim.account_id == claimant_id),
                    ),
                )
                .exists(),
            )
            .values(
                account_id=claimant_id,
                claimed_at=now,
                claim_token=token,
                expires_at=now + timedelta(minutes=expiry_minutes),
            )
            .returning(HitlClaim.id)
        )
        result = await session.execute(stmt)
        claimed_id = result.scalar_one_or_none()
        if claimed_id is None:
            # The UPDATE matched no row — a concurrent claim/decision/run-
            # terminal race. Re-read the run and the gate and raise the error
            # naming the actual cause (see _raise_claim_race_error).
            await self._raise_claim_race_error(session, run_id=run_id, review_id=review_id, org_id=org_id)

        gate = await session.get(HitlClaim, claimed_id, populate_existing=True)
        if gate is None:
            raise GateVanishedError(run_id, review_id, "claimed")

        # Re-verify team membership — the check above ran before the atomic
        # UPDATE, creating a TOCTOU window where the user could have been
        # removed from the team.  If they're no longer a member, the helper
        # undoes the claim and raises.
        await self._revert_claim_if_membership_lost(
            session,
            gate_check=gate_check,
            claimed_id=claimed_id,
            run_id=run_id,
            review_id=review_id,
            org_id=org_id,
            claimant_id=claimant_id,
            now=now,
        )

        # PRD §8.12 ``hitl_claimed``: the claim acquisition itself was never
        # audited — only the later ``hitl.claim_expired``/decision events were.
        # Failure-isolated: a broken audit append must never fail the claim
        # (the savepoint rollback undoes only the audit write).
        claim_payload: dict[str, Any] = {
            "pipeline_run_id": str(run_id),
            "node_id": review_id,
            "team_id": str(gate_check.required_team_id) if gate_check.required_team_id else None,
            "expiry_minutes": expiry_minutes,
        }
        # FAR-611: client-type enrichment — only recorded when the caller knows
        # the credential kind (REST routes / MCP); internal callers omit the key.
        if client_type is not None:
            claim_payload["client_type"] = client_type
        try:
            await append_audit_event(
                session,
                org_id=org_id,
                event_type="hitl_claimed",
                actor_user_id=claimant_id,
                resource_type="hitl_claim",
                resource_id=claimed_id,
                payload_json=claim_payload,
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            _log.warning(
                "hitl_manager.claim_audit_failed",
                extra={"run_id": str(run_id), "review_id": review_id, "org_id": str(org_id)},
            )

        # FAR-2704: a claim token was just issued (the review page's claim).
        record_hitl_claim_token(
            pipeline_name=await self._pipeline_name_for_metrics(session, pipeline_id=gate.pipeline_id, org_id=org_id),
            status="claimed",
        )
        return gate

    # ------------------------------------------------------------------
    # Claim helpers (S3776 split — claim() orchestrates these)
    # ------------------------------------------------------------------

    @staticmethod
    def _validate_claimable(gate_check: HitlClaim, claimant_id: uuid.UUID) -> bool:
        """Raise unless ``gate_check`` is still claimable by ``claimant_id``.

        Enforces the gate-side preconditions of a claim: no decision yet, and
        no OTHER account holding the claim. Returns ``True`` when the claimant
        already holds the gate (same-account re-claim, FAR-686) and ``False``
        when the gate is unclaimed. ``gate_check.run_id``/``review_id`` are the
        keys the caller fetched the row by, so the raised errors carry the same
        identifiers as before.
        """
        if gate_check.decision is not None:
            raise GateAlreadyDecidedError(gate_check.run_id, gate_check.review_id)
        # Same-account re-claim (FAR-686): raise only when ANOTHER account
        # holds the claim.
        if gate_check.account_id is not None and gate_check.account_id != claimant_id:
            raise AlreadyClaimedError(gate_check.run_id, gate_check.review_id)
        return gate_check.account_id == claimant_id

    async def _load_run_for_gate(
        self,
        session: AsyncSession,
        *,
        run_id: uuid.UUID,
        review_id: str,
        org_id: uuid.UUID,
        same_account_reclaim: bool,
    ) -> None:
        """Load the run behind a HITL gate and enforce the claimable-status guard.

        FAR-612: the run itself must be waiting for a human (or parked on a
        human decision). An undecided gate on any other status is data rot
        (e.g. orphaned rows left by the since-fixed auto-approve bug) --
        claiming it would flip a terminal run to "claimed" via the route's
        update_run_status. ``hitl_parked`` is deliberately INCLUDED: per
        FAR-604 D2 a parked run's gate stays OPEN AND CLAIMABLE (park !=
        decide) until a decision un-parks it, so a parked run must remain
        claimable. Org-scoped so a foreign run id can never be probed
        through this check.

        FAR-686: a same-account re-claim targets a run the claim itself
        flipped to "claimed" (the claim route's update_run_status), so the
        strict awaiting_human/hitl_parked guard would make token recovery
        impossible during the claimed-but-undecided window. ``claimed`` is
        accepted ONLY for the SAME-account re-claim arm; fresh and
        cross-account claims keep the FAR-612 data-rot guard as shipped.
        """
        run_result = await session.execute(select(Run).where(Run.id == run_id, Run.organisation_id == org_id))
        run = run_result.scalar_one_or_none()
        if run is None:
            raise GateNotFoundError(run_id, review_id)
        # FAR-645: the fresh/cross-account set is single-sourced on
        # HITL_CLAIMABLE_RUN_STATUSES -- the same set the atomic UPDATE's
        # EXISTS predicate enforces, so the pre-check cannot drift from
        # the atomic guard.
        allowed_statuses: frozenset[str] = HITL_CLAIMABLE_RUN_STATUSES
        if same_account_reclaim:
            allowed_statuses = HITL_CLAIMABLE_RUN_STATUSES | {"claimed"}
        if run.status not in allowed_statuses:
            raise RunNotAwaitingError(run_id, run.status)

    async def _assert_team_member_for_claim(
        self,
        session: AsyncSession,
        *,
        gate_check: HitlClaim,
        run_id: uuid.UUID,
        review_id: str,
        org_id: uuid.UUID,
        claimant_id: uuid.UUID,
    ) -> None:
        """Team-scoped claim pre-check: lock the gate row, then check membership.

        For a gate with ``required_team_id``, locks the gate row (``FOR
        UPDATE``) so the team check is serialised with the claim UPDATE,
        re-checks decision/claim state under the lock (it may have changed
        since the fast pre-check), and verifies the claimant holds a
        ``runner``/``operator`` membership of the required team. No-op for
        org-scoped gates.
        """
        if gate_check.required_team_id is None:
            return
        # Lock the gate row so the team check is serialised with the UPDATE.
        locked_result = await session.execute(select(HitlClaim).where(HitlClaim.id == gate_check.id).with_for_update())
        locked_gate = locked_result.scalar_one_or_none()
        if locked_gate is None:
            raise GateNotFoundError(run_id, review_id)
        if locked_gate.decision is not None:
            raise GateAlreadyDecidedError(run_id, review_id)
        if locked_gate.account_id is not None and locked_gate.account_id != claimant_id:
            raise AlreadyClaimedError(run_id, review_id)
        tm_result = await session.execute(
            select(TeamMembership).where(
                TeamMembership.team_id == gate_check.required_team_id,
                TeamMembership.account_id == claimant_id,
                TeamMembership.organisation_id == org_id,
                TeamMembership.role.in_(_TEAM_CLAIM_ROLES),
            )
        )
        if tm_result.scalar_one_or_none() is None:
            raise NotTeamMemberError(
                run_id=run_id,
                review_id=review_id,
                team_id=gate_check.required_team_id,
                user_id=claimant_id,
            )

    async def _raise_claim_race_error(
        self,
        session: AsyncSession,
        *,
        run_id: uuid.UUID,
        review_id: str,
        org_id: uuid.UUID,
    ) -> NoReturn:
        """The claim UPDATE matched no row — re-read run + gate, raise the real cause.

        Either another operator claimed the gate between the pre-check and the
        write (AlreadyClaimedError), the gate was DECIDED in the same window
        (GateAlreadyDecidedError), or the run went terminal in the same window
        and the run-status EXISTS predicate refused the claim
        (RunNotAwaitingError, FAR-645). Re-read the run and the gate so the
        raised error names the actual cause instead of a generic
        already-claimed.
        """
        race_run_result = await session.execute(select(Run).where(Run.id == run_id, Run.organisation_id == org_id))
        race_run = race_run_result.scalar_one_or_none()
        # "claimed" needs no RunNotAwaitingError: it is the same-account
        # re-claim's own window status (FAR-686) or another operator's fresh
        # claim — either way the accurate cause is the gate's account/decision
        # state, re-read below.
        if race_run is not None and race_run.status not in HITL_CLAIMABLE_RUN_STATUSES and race_run.status != "claimed":
            raise RunNotAwaitingError(run_id, race_run.status)
        race_gate_result = await session.execute(
            select(HitlClaim).where(
                HitlClaim.run_id == run_id,
                HitlClaim.review_id == review_id,
                HitlClaim.organisation_id == org_id,
            )
        )
        race_gate = race_gate_result.scalar_one_or_none()
        if race_gate is None:
            raise GateNotFoundError(run_id, review_id)
        if race_gate.decision is not None:
            raise GateAlreadyDecidedError(run_id, review_id)
        raise AlreadyClaimedError(run_id, review_id)

    async def _revert_claim_if_membership_lost(
        self,
        session: AsyncSession,
        *,
        gate_check: HitlClaim,
        claimed_id: uuid.UUID,
        run_id: uuid.UUID,
        review_id: str,
        org_id: uuid.UUID,
        claimant_id: uuid.UUID,
        now: datetime,
    ) -> None:
        """Re-verify team membership after the claim UPDATE; undo the claim if lost.

        The pre-claim team check ran before the atomic UPDATE, creating a
        TOCTOU window where the user could have been removed from the team.
        If they're no longer a member, reset the claim row to unclaimed and
        raise. No-op for org-scoped gates.
        """
        if gate_check.required_team_id is None:
            return
        tm_still = await session.execute(
            select(TeamMembership).where(
                TeamMembership.team_id == gate_check.required_team_id,
                TeamMembership.account_id == claimant_id,
                TeamMembership.organisation_id == org_id,
                TeamMembership.role.in_(_TEAM_CLAIM_ROLES),
            )
        )
        if tm_still.scalar_one_or_none() is None:
            await session.execute(update(HitlClaim).where(HitlClaim.id == claimed_id).values(account_id=None, claimed_at=None, claim_token=None, expires_at=now))
            raise NotTeamMemberError(
                run_id=run_id,
                review_id=review_id,
                team_id=gate_check.required_team_id,
                user_id=claimant_id,
            )

    # ------------------------------------------------------------------
    # Approve / Reject
    # ------------------------------------------------------------------

    async def approve_with_modification(
        self,
        session: AsyncSession,
        *,
        run_id: uuid.UUID,
        review_id: str,
        org_id: uuid.UUID,
        claim_token: str,
        modified_output: dict[str, Any],
        actor_id: uuid.UUID | None = None,
        decision_payload: dict[str, Any] | None = None,
        client_type: str | None = None,
        answer: dict[str, Any] | None = None,
    ) -> HitlClaim:
        """Record approval with a modified output payload.

        Logs a ``hitl.output_modified`` audit event documenting the change,
        then logs the standard ``hitl.output_delivered`` event.

        ``answer`` (FAR-907): optional choice answer dict
        (``{"kind": "choice", "option_id": "<id>"}``) recorded on the
        ``hitl.output_modified`` audit event so the selected option is
        queryable alongside the modification.

        ``client_type`` (FAR-611): the caller's credential kind recorded on
        both audit events when known (``"browser"`` / ``"api_key"`` /
        ``"mcp"``); internal callers omit it.

        Raises on missing token, expired token, or decided gate, and
        ``DecisionPayloadError`` when the supplied *decision_payload* violates
        the payload contract (FAR-541 iteration 4: ``_decide`` is the single
        stamp authority — foreign-stamped, non-serialisable, and oversized
        payloads are refused).
        """
        if decision_payload is None:
            decision_payload = {"action": "approved", "modified_output": modified_output}
        gate = await self._decide(
            session,
            run_id=run_id,
            review_id=review_id,
            org_id=org_id,
            claim_token=claim_token,
            decision=_DECISION_APPROVED,
            decision_payload=decision_payload,
            decided_by=actor_id,
        )

        audit_kwargs: dict[str, Any] = {}
        if answer is not None:
            # FAR-907: record the chosen option on the modification audit event.
            audit_kwargs["answer"] = answer
        await self._log_audit_and_deliver(
            session,
            gate,
            org_id=org_id,
            actor_id=actor_id,
            events=[
                (
                    "hitl.output_modified",
                    self._base_audit_payload(gate, client_type=client_type, modified_output=modified_output, **audit_kwargs),
                ),
                ("hitl.output_delivered", self._base_audit_payload(gate, client_type=client_type, modified=True)),
            ],
            client_type=client_type,
            # FAR-3152: an approve-with-modification is an approval outcome, but
            # the pack must be able to tell it apart from a plain approve.
            outcome=OUTCOME_APPROVED,
            output_modified=True,
        )
        # FAR-611: approve-sweep anomaly alarm — failure-isolated so a broken
        # alarm can never fail the committed decision.
        await self._run_sweep_alarm(session, org_id=org_id, actor_id=actor_id, gate=gate)

        return gate

    async def approve(
        self,
        session: AsyncSession,
        *,
        run_id: uuid.UUID,
        review_id: str,
        org_id: uuid.UUID,
        claim_token: str,
        actor_id: uuid.UUID | None = None,
        decision_payload: dict[str, Any] | None = None,
        client_type: str | None = None,
        answer: dict[str, Any] | None = None,
        manual_output: bool = False,
    ) -> HitlClaim:
        """Record approval and log a ``hitl.output_delivered`` audit event.

        ``manual_output`` (FAR-3152) is the EXPLICIT signal that this decision is
        a manual-input node OUTPUT SUBMISSION, not a gate approval. The submit
        route shares the approve write path, but recording it as an approval in
        the run's evidence pack would be false: the human authored the output at
        a manual node, there is no gate and no approval count. When set, the
        run-scoped evidence records ``outcome="manual_output_submitted"`` and a
        null ``required_approvals``. It is threaded explicitly from the submit
        path rather than inferred from a missing ``gate_config_json`` (legacy
        gates share that shape).

        ``client_type`` (FAR-611): the caller's credential kind recorded on
        the audit event when known (``"browser"`` / ``"api_key"`` /
        ``"mcp"``); internal callers omit it.

        ``answer`` (FAR-860): optional choice answer dict
        (``{"kind": "choice", "option_id": "<id>"}``) enriched into the
        audit event for queryability.

        Raises on missing token, expired token, or decided gate, and
        ``DecisionPayloadError`` when the supplied *decision_payload* violates
        the payload contract (FAR-541 iteration 4: ``_decide`` is the single
        stamp authority — foreign-stamped, non-serialisable, and oversized
        payloads are refused).
        """
        if decision_payload is None:
            decision_payload = {"action": "approved"}
        gate = await self._decide(
            session,
            run_id=run_id,
            review_id=review_id,
            org_id=org_id,
            claim_token=claim_token,
            decision=_DECISION_APPROVED,
            decision_payload=decision_payload,
            decided_by=actor_id,
        )

        audit_kwargs: dict[str, Any] = {}
        if answer is not None:
            audit_kwargs["answer"] = answer
        await self._log_audit_and_deliver(
            session,
            gate,
            org_id=org_id,
            actor_id=actor_id,
            events=[("hitl.output_delivered", self._base_audit_payload(gate, client_type=client_type, **audit_kwargs))],
            client_type=client_type,
            # FAR-3152: the terminal OUTCOME is explicit; a manual-output
            # submission is not a gate approval and carries no approval count.
            outcome=OUTCOME_MANUAL_OUTPUT_SUBMITTED if manual_output else OUTCOME_APPROVED,
            required_approvals=None if manual_output else REQUIRED_APPROVALS,
        )
        # FAR-611: approve-sweep anomaly alarm — failure-isolated so a broken
        # alarm can never fail the committed decision.
        await self._run_sweep_alarm(session, org_id=org_id, actor_id=actor_id, gate=gate)

        return gate

    async def reject(
        self,
        session: AsyncSession,
        *,
        run_id: uuid.UUID,
        review_id: str,
        org_id: uuid.UUID,
        claim_token: str,
        actor_id: uuid.UUID | None = None,
        reason: str | None = None,
        decision_payload: dict[str, Any] | None = None,
        client_type: str | None = None,
    ) -> HitlClaim:
        """Record rejection and log a ``hitl.output_rejected`` audit event.

        ``client_type`` (FAR-611): the caller's credential kind recorded on
        the audit event when known (``"browser"`` / ``"api_key"`` /
        ``"mcp"``); internal callers omit it.

        Raises on missing token, expired token, or decided gate, and
        ``DecisionPayloadError`` when the supplied *decision_payload* violates
        the payload contract (FAR-541 iteration 4: ``_decide`` is the single
        stamp authority — foreign-stamped, non-serialisable, and oversized
        payloads are refused).
        """
        if decision_payload is None:
            decision_payload = {"action": "rejected"}
            if reason is not None:
                decision_payload["reason"] = reason
        gate = await self._decide(
            session,
            run_id=run_id,
            review_id=review_id,
            org_id=org_id,
            claim_token=claim_token,
            decision=_DECISION_REJECTED,
            decision_payload=decision_payload,
            decided_by=actor_id,
        )

        extra: dict[str, Any] = {}
        if reason is not None:
            extra["reason"] = reason
        await self._log_audit_and_deliver(
            session,
            gate,
            org_id=org_id,
            actor_id=actor_id,
            events=[("hitl.output_rejected", self._base_audit_payload(gate, client_type=client_type, **extra))],
            client_type=client_type,
            outcome=OUTCOME_REJECTED,
        )

        return gate

    async def deliver_manual(
        self,
        session: AsyncSession,
        *,
        run_id: uuid.UUID,
        review_id: str,
        org_id: uuid.UUID,
        claim_token: str,
        output: dict[str, Any],
        actor_id: uuid.UUID | None = None,
        decision_payload: dict[str, Any] | None = None,
        client_type: str | None = None,
        answer: dict[str, Any] | None = None,
    ) -> HitlClaim:
        """Record manual delivery and log a ``hitl.manual_delivery`` audit event.

        The reviewer provides *output* directly instead of routing to a
        correction run or back to the agent. The output is validated against
        the expected output schema (if available) and the run resumes past the
        HITL gate with the manually-supplied value.

        ``client_type`` (FAR-611): the caller's credential kind recorded on
        the audit event when known (``"browser"`` / ``"api_key"`` /
        ``"mcp"``); internal callers omit it.

        ``answer`` (FAR-860): optional choice answer dict enriched into the
        audit event for queryability.

        Raises on missing token, expired token, or decided gate, and
        ``DecisionPayloadError`` when the supplied *decision_payload* violates
        the payload contract (FAR-541 iteration 4: ``_decide`` is the single
        stamp authority — foreign-stamped, non-serialisable, and oversized
        payloads are refused).
        Sets ``delivered_at`` on the claim after successful audit logging.
        On audit failure the exception propagates and the transaction rolls back.
        """
        if decision_payload is None:
            decision_payload = {"action": "deliver_manual", "output": output}
        gate = await self._decide(
            session,
            run_id=run_id,
            review_id=review_id,
            org_id=org_id,
            claim_token=claim_token,
            decision=_DECISION_DELIVER_MANUAL,
            decision_payload=decision_payload,
            decided_by=actor_id,
        )

        audit_kwargs: dict[str, Any] = {"manual_output": output}
        if answer is not None:
            audit_kwargs["answer"] = answer
        await self._log_audit_and_deliver(
            session,
            gate,
            org_id=org_id,
            actor_id=actor_id,
            events=[
                (
                    "hitl.manual_delivery",
                    self._base_audit_payload(gate, client_type=client_type, **audit_kwargs),
                )
            ],
            client_type=client_type,
            outcome=OUTCOME_DELIVER_MANUAL,
        )
        # FAR-611: approve-sweep anomaly alarm — failure-isolated so a broken
        # alarm can never fail the committed decision. A pure manual-delivery
        # sweep (REST /runs/{run}/hitl/{gate}/deliver-manual, MCP deliver_manual)
        # writes a ``hitl.manual_delivery`` event counted by the detection
        # aggregate, so it must trip the same alarm as an approve.
        await self._run_sweep_alarm(session, org_id=org_id, actor_id=actor_id, gate=gate)

        return gate

    # ------------------------------------------------------------------
    # Expiry
    # ------------------------------------------------------------------

    async def expire_stale(
        self,
        session: AsyncSession,
        org_id: uuid.UUID,
    ) -> list[dict[str, Any]]:
        """Reset claims whose TTL has passed. Returns list of {run_id, review_id} expired."""
        now = datetime.now(UTC)
        stmt = (
            update(HitlClaim)
            .where(
                HitlClaim.organisation_id == org_id,
                HitlClaim.expires_at < now,
                HitlClaim.account_id.is_not(None),
                HitlClaim.decision.is_(None),
            )
            .values(account_id=None, claimed_at=None, claim_token=None, expires_at=now)
            .returning(HitlClaim.run_id, HitlClaim.review_id, HitlClaim.pipeline_id)
        )
        rows = (await session.execute(stmt)).all()
        expired: list[dict[str, Any]] = []
        for row in rows:
            # FAR-2704: the claim token expired and the gate is back to
            # unclaimed-but-still-pending, so only the CLAIM-TOKEN signal is
            # emitted (the gate itself is still pending - the reviews-active
            # gauge must not move). ``getattr`` keeps this tolerant of a caller
            # that supplied a narrower RETURNING shape.
            pipeline_id = getattr(row, "pipeline_id", None)
            pipeline_name = await self._pipeline_name_for_metrics(session, pipeline_id=pipeline_id, org_id=org_id) if pipeline_id is not None else "unknown"
            record_hitl_claim_token(pipeline_name=pipeline_name, status="expired")
            expired.append({"run_id": row.run_id, "review_id": row.review_id})
        # FAR-2704: re-derive the pending-gates level from the database after the
        # expiry pass (distinct pipelines only). An expired CLAIM leaves the gate
        # pending; an expired REVIEW that cancelled its run does not, so the
        # absolute count is what brings the gauge back down.
        expired_pipeline_ids: set[uuid.UUID] = {row.pipeline_id for row in rows if isinstance(getattr(row, "pipeline_id", None), uuid.UUID)}
        for pipeline_id in expired_pipeline_ids:
            await self.sync_active_gauge(session, org_id=org_id, pipeline_id=pipeline_id)
        return expired

    # ------------------------------------------------------------------
    # Read
    # ------------------------------------------------------------------

    async def get_gate(
        self,
        session: AsyncSession,
        *,
        run_id: uuid.UUID,
        review_id: str,
        org_id: uuid.UUID,
    ) -> HitlClaim | None:
        return await self._get(session, run_id=run_id, review_id=review_id, org_id=org_id)

    async def list_pending(
        self,
        session: AsyncSession,
        org_id: uuid.UUID,
        *,
        include_claimed: bool = True,
        account_id: uuid.UUID | None = None,
    ) -> list[HitlClaim]:
        """All undecided gates for the org whose run is still actionable.

        Joined to ``runs`` and filtered to runs in ``awaiting_human``,
        ``claimed``, or ``hitl_parked`` status (FAR-612, FAR-604): an
        undecided gate on any other run status is data rot (e.g. orphaned
        rows left by the since-fixed auto-approve bug), not pending work.
        Held (claimed) gates are included so consumers can render the
        claimed state; parked runs' gates stay listed so they are not lost.

        Claimed-but-undecided gates are included by default (FAR-686: the
        org review endpoint passes this through so a claimed gate stays
        visible and actionable instead of vanishing on refresh); pass
        ``include_claimed=False`` to restrict to UNCLAIMED gates only.

        ``account_id`` applies the viewer account-team membership clamp
        (viewer-scoped HITL reads): only gates on org-level runs or runs whose
        effective owner team the account belongs to are returned.
        ``hitl_claims`` carries only the org-only RLS policy, so this
        predicate is the only team boundary on the read.
        """
        filters: list[Any] = [
            HitlClaim.organisation_id == org_id,
            HitlClaim.decision.is_(None),
            Run.status.in_(HITL_ACTIONABLE_RUN_STATUSES),
        ]
        if not include_claimed:
            filters.append(HitlClaim.account_id.is_(None))
        stmt = select(HitlClaim).join(Run, HitlClaim.run_id == Run.id)
        if account_id is not None:
            stmt = stmt.join(Pipeline, Run.pipeline_id == Pipeline.id).where(
                account_team_scope_clause(
                    func.coalesce(Run.owner_team_id, Pipeline.owner_team_id),
                    account_id,
                )
            )
        result = await session.execute(stmt.where(*filters))
        return list(result.scalars())

    async def list_overdue(
        self,
        session: AsyncSession,
        org_id: uuid.UUID,
        *,
        threshold_minutes: int = DEFAULT_OVERDUE_THRESHOLD_MINUTES,
    ) -> list[dict[str, Any]]:
        """Return gates whose ``claimed_at`` exceeds the overdue threshold.

        Only gates that are claimed but not yet decided are considered.
        """
        now = datetime.now(UTC)
        threshold = timedelta(minutes=threshold_minutes)
        result = await session.execute(
            select(HitlClaim).where(
                HitlClaim.organisation_id == org_id,
                HitlClaim.account_id.is_not(None),
                HitlClaim.decision.is_(None),
                HitlClaim.claimed_at.is_not(None),
                HitlClaim.claimed_at < now - threshold,
            )
        )
        gates = list(result.scalars())
        return [
            {
                "run_id": g.run_id,
                "review_id": g.review_id,
                "claimed_by": g.account_id,
                "claimed_at": g.claimed_at,
                "minutes_overdue": int((now - g.claimed_at).total_seconds() / 60),
            }
            for g in gates
            if g.claimed_at is not None
        ]

    async def count_overdue(
        self,
        session: AsyncSession,
        org_id: uuid.UUID,
        *,
        threshold_minutes: int = DEFAULT_OVERDUE_THRESHOLD_MINUTES,
    ) -> int:
        """Return the number of gates that exceed the overdue threshold."""
        now = datetime.now(UTC)
        threshold = timedelta(minutes=threshold_minutes)
        result = await session.execute(
            select(func.count())
            .where(
                HitlClaim.organisation_id == org_id,
                HitlClaim.account_id.is_not(None),
                HitlClaim.decision.is_(None),
                HitlClaim.claimed_at.is_not(None),
                HitlClaim.claimed_at < now - threshold,
            )
            .select_from(HitlClaim)
        )
        return result.scalar() or 0

    # ------------------------------------------------------------------
    # Internal
    # ------------------------------------------------------------------

    async def _get(
        self,
        session: AsyncSession,
        *,
        run_id: uuid.UUID,
        review_id: str,
        org_id: uuid.UUID,
    ) -> HitlClaim | None:
        result = await session.execute(
            select(HitlClaim).where(
                HitlClaim.run_id == run_id,
                HitlClaim.review_id == review_id,
                HitlClaim.organisation_id == org_id,
            )
        )
        return result.scalar_one_or_none()

    @staticmethod
    async def _resolve_gate_revision(
        session: AsyncSession,
        *,
        run_id: uuid.UUID,
        org_id: uuid.UUID,
        explicit: str | None,
    ) -> str | None:
        """Resolve the revision a gate is raised for (FAR-2837, FAR-3694).

        An explicit ``revision`` (an internal/test seam) wins. Otherwise the
        revision is the composite digest of the run's ``input_hash`` and the
        governance-content fingerprint of its frozen snapshot
        (``revision_for_snapshot``). A missing run or snapshot (defensive: a
        gate is always raised for a live run) yields ``None``; the resume check
        treats ``None`` as "cannot validate" and skips, so a legacy/edge row is
        never retro-invalidated.
        """
        if explicit is not None:
            return explicit
        result = await session.execute(
            select(Run.input_hash, PipelineSnapshot)
            .join(PipelineSnapshot, PipelineSnapshot.id == Run.snapshot_id)
            .where(
                Run.id == run_id,
                Run.organisation_id == org_id,
                PipelineSnapshot.organisation_id == org_id,
            )
        )
        row = result.one_or_none()
        if row is None:
            return None
        return revision_for_snapshot(row[0], row[1])

    async def _decide(
        self,
        session: AsyncSession,
        *,
        run_id: uuid.UUID,
        review_id: str,
        org_id: uuid.UUID,
        claim_token: str,
        decision: str,
        decision_payload: dict[str, Any] | None = None,
        decided_by: uuid.UUID | None = None,
    ) -> HitlClaim:
        """Record a decision on the claim row — the STAMP authority (FAR-541).

        ``decided_by`` (FAR-748) is the deciding account id, seeded on the
        same UPDATE that commits the decision (``account_id`` is NULLed by
        the same UPDATE — it is the claimant, not the decider). The sweep
        alarm's detection reads this column instead of the audit chain.

        Decision-payload contract (FAR-541 iteration 3): the persisted payload
        shape is ``{"action": <verdict>, "review_id": <this row's gate id>}``
        plus any per-action members (``output``/``modified_output``/``reason``/
        ``notes``). ``_decide`` is the single stamp authority: a payload
        WITHOUT a ``review_id`` is stamped with this row's gate id here; a
        payload already stamped for a DIFFERENT gate raises
        ``DecisionPayloadError`` (a foreign-stamped decision is never
        persisted). Call-site stamps (API routes / MCP) remain — they feed the
        DIRECT ``executor.resume`` injection which bypasses ``_decide``.

        Recognized actions are enforced at RESUME time by each consumer, not
        here:

        * HITL gate nodes: ``approved`` / ``rejected`` / ``deliver_manual``
        * manual nodes: the node's own id as ``review_id`` + ``output``
        * conformance overrides: ``approved`` / ``deliver_manual`` / ``skip`` /
          ``replay`` (the latter two are stamped by the recover-node route)

        Raises on missing token, expired token, decided gate, or a
        malformed/foreign-stamped payload.
        """
        # FAR-1610 lock bound: the decide path is a REQUEST path. Issue the
        # transaction-scoped bound at the TOP, before this method's first lock
        # (the HitlClaim decision UPDATE below), in the caller's transaction —
        # it therefore also bounds the subsequent ``unpark_parked_run`` write on
        # the hot ``runs`` row (``db.crud.run`` stays unbounded — FAR-1601). A
        # contended row surfaces as a bounded 55P03 the caller maps to a
        # visible error; the whole decision transaction rolls back together, so
        # the decision and the un-park are never half-applied.
        await set_mutation_row_lock_timeout(session)
        now = datetime.now(UTC)

        # FAR-541 (iteration 3): stamp authority. A payload without a stamp is
        # stamped with THIS row's gate id; a foreign stamp is refused before
        # any DB write. Copied (not mutated) so the caller's dict — reused for
        # the direct executor.resume injection — is untouched. A non-dict
        # payload skips stamping here and is rejected by the validator below.
        decision_payload = self._stamp_decision_payload(decision_payload, decision, review_id)

        # Validate the resume payload shape at write (B1): it must be a dict
        # and any output/modified_output members must be dicts. Oversized
        # payloads are refused with a clear 422 so the human's verdict is never
        # silently truncated or auto-approved as an empty dict on recovery.
        self._validate_decision_payload(decision_payload, review_id=review_id)

        # OBS-02: the decision payload is a durable JSONB sink on hitl_claims.
        # Scrub caller-supplied credential-named values and secret-shaped text
        # (modified_output / output / answer / notes / reason) AFTER validation
        # (the validator rejects cycles and non-dicts) and re-validate the
        # persisted shape/size. The caller's dict is untouched — it still feeds
        # the direct executor.resume injection in the same request.
        decision_payload = self._scrub_durable_json(decision_payload)
        self._validate_decision_payload(decision_payload, review_id=review_id)

        self._validate_claim_jwt(claim_token, run_id=run_id, review_id=review_id)

        stmt = self._build_decision_stmt(
            run_id=run_id,
            review_id=review_id,
            org_id=org_id,
            claim_token=claim_token,
            decision=decision,
            decided_by=decided_by,
            now=now,
            decision_payload=decision_payload,
        )
        result = await session.execute(stmt)
        claim_id = result.scalar_one_or_none()
        if claim_id is None:
            existing = await self._get(session, run_id=run_id, review_id=review_id, org_id=org_id)
            self._raise_decision_conflict(existing, run_id=run_id, review_id=review_id, claim_token=claim_token)
        # FAR-604 D3 un-park on decision: a run the park sweep moved to
        # ``hitl_parked`` re-enters normal admission the moment its gate is
        # decided — approve resumes from the checkpoint (the API route's
        # executor.resume), reject resumes through the same path and routes
        # to the gate's reject route (``reject_target`` config or a reject
        # edge) when one is configured — with no reject route the run ENDS
        # ``rejected`` (FAR-1487; ``on_reject: proceed`` opts back into
        # continuing along the normal path). The MCP approve path now resumes
        # inline AFTER this transaction commits; a resume that fails before its
        # claim, or any caller that only records the decision, leaves the run
        # ``awaiting_human`` with a committed decision, which
        # dispatcher_reconcile's gated recovery then resumes.
        # The guarded predicate makes this a no-op for every non-parked run.
        # Shared transition (qa F15) — the gate coalescing's supersede
        # close-out issues the identical write through the same helper.
        await unpark_parked_run(session, run_id=run_id, org_id=org_id)
        gate = await session.get(HitlClaim, claim_id, populate_existing=True)
        if gate is None:
            raise GateVanishedError(run_id, review_id, "decided")
        # FAR-2704: the gate is no longer awaiting a human - emit the decision
        # transition, the time a human took, and the pending-gates decrement.
        # _decide is the SINGLE decision authority (approve / approve-with-
        # modification / reject / deliver_manual all route through it).
        metric_name = await self._pipeline_name_for_metrics(session, pipeline_id=gate.pipeline_id, org_id=org_id)
        hitl_status = "approved" if decision in _APPROVAL_EQUIVALENT_DECISIONS else "rejected"
        record_hitl_review(pipeline_name=metric_name, hitl_status=hitl_status)
        fired_at = getattr(gate, "created_at", None) or getattr(gate, "claimed_at", None)
        if isinstance(fired_at, datetime):
            fired_utc = fired_at if fired_at.tzinfo is not None else fired_at.replace(tzinfo=UTC)
            record_hitl_review_time(pipeline_name=metric_name, seconds=max((now - fired_utc).total_seconds(), 0.0))
        await self.sync_active_gauge(session, org_id=org_id, pipeline_id=gate.pipeline_id, pipeline_name=metric_name)
        return gate

    @staticmethod
    def _scrub_durable_json(value: Mapping[str, Any] | None) -> dict[str, Any] | None:
        """Return a copy of *value* with credentials replaced (OBS-02).

        Fresh (unscrubbed) payloads are deep-copied by ``scrub_credentials``;
        a clean payload is returned unchanged, so the caller's dict is never
        mutated in either case. A pre-masked value stays as-is (idempotent).
        """
        if value is None:
            return None
        scrubbed, _changed = scrub_credentials(value, sentinel=_HITL_DURABLE_REDACTED, scrub_keys=True)
        return cast(dict[str, Any], scrubbed)

    @staticmethod
    def _stamp_decision_payload(
        decision_payload: dict[str, Any] | None,
        decision: str,
        review_id: str,
    ) -> dict[str, Any] | None:
        """Stamp an unstamped payload with this row's gate id (never mutate)."""
        if decision_payload is None:
            return {"action": decision, "review_id": review_id}
        if isinstance(decision_payload, dict) and decision_payload.get("review_id") is None:
            return {**decision_payload, "review_id": review_id}
        return decision_payload

    def _validate_claim_jwt(self, claim_token: str, *, run_id: uuid.UUID, review_id: str) -> None:
        """Validate JWT signature and scope before attempting the SQL UPDATE.

        Expiry is checked separately via the SQL WHERE clause (``expires_at >
        now``) so that the DB remains the authoritative source of truth for TTL.
        """
        if not self._secret_key or not self._looks_like_jwt(claim_token):
            return
        try:
            _decode_claim_jwt(claim_token, self._secret_key, run_id=str(run_id), review_id=review_id)
        except ExpiredSignatureError as err:
            raise ClaimTokenExpiredError from err
        except JWTError as err:
            raise ClaimTokenInvalidError from err

    @staticmethod
    def _build_decision_stmt(
        *,
        run_id: uuid.UUID,
        review_id: str,
        org_id: uuid.UUID,
        claim_token: str,
        decision: str,
        decided_by: uuid.UUID | None,
        now: datetime,
        decision_payload: dict[str, Any] | None,
    ) -> Update:
        """Build the guarded HitlClaim decision UPDATE."""
        return (
            update(HitlClaim)
            .where(
                HitlClaim.run_id == run_id,
                HitlClaim.review_id == review_id,
                HitlClaim.organisation_id == org_id,
                HitlClaim.decision.is_(None),
                HitlClaim.claim_token == claim_token,
                HitlClaim.expires_at.is_not(None),
                HitlClaim.expires_at > now,
            )
            .values(
                decision=decision,
                decided_by=decided_by,
                decision_at=now,
                decision_payload=decision_payload,
                account_id=None,
                claim_token=None,
                expires_at=now,
            )
            .returning(HitlClaim.id)
        )

    @staticmethod
    def _raise_decision_conflict(
        existing: HitlClaim | None,
        *,
        run_id: uuid.UUID,
        review_id: str,
        claim_token: str,
    ) -> NoReturn:
        """Map a zero-row UPDATE onto its specific decision error."""
        if existing is None:
            raise GateNotFoundError(run_id, review_id)
        if existing.decision is not None:
            raise GateAlreadyDecidedError(run_id, review_id)
        if existing.claim_token is None:
            raise ClaimTokenExpiredError
        if existing.claim_token != claim_token:
            raise ClaimTokenInvalidError
        raise ClaimTokenExpiredError

    @staticmethod
    def _looks_like_jwt(token: str) -> bool:
        """Rough heuristic: a JWT has exactly 2 dots (3 base64 segments)."""
        return token.count(".") == 2

    @staticmethod
    def _validate_decision_payload(payload: dict[str, Any] | None, *, review_id: str | None = None) -> None:
        """Validate the resume payload shape at write (B1).

        Rules:
        - ``None`` is allowed (legacy/payload-less decisions).
        - A non-dict payload is rejected (a gate must never be recovered with
          a corrupted decision).
        - FAR-541 (iteration 3): when *review_id* is given and the payload is
          stamped for a DIFFERENT gate, it is rejected — a foreign-stamped
          decision must never be persisted (``_decide`` stamps missing stamps
          itself; only a MISMATCH reaches this check).
        - ``output`` / ``modified_output`` members must be dicts.
        - The serialised payload must not exceed ``_DECISION_PAYLOAD_MAX_BYTES``.

        Raises ``DecisionPayloadError`` on any violation.
        """
        if payload is None:
            return
        if not isinstance(payload, dict):
            raise DecisionPayloadError("decision_payload must be a JSON object")
        if review_id is not None:
            stamped = payload.get("review_id")
            if stamped is not None and str(stamped) != str(review_id):
                raise DecisionPayloadError(f"decision_payload is stamped for gate {stamped!r}, not the target gate {review_id!r}")
        for key in ("output", "modified_output"):
            value = payload.get(key)
            if value is not None and not isinstance(value, dict):
                raise DecisionPayloadError(f"decision_payload.{key} must be a JSON object")
        try:
            size = len(json.dumps(payload, default=str).encode("utf-8"))
        except (TypeError, ValueError) as err:
            raise DecisionPayloadError("decision_payload must be JSON-serialisable") from err
        if size > _DECISION_PAYLOAD_MAX_BYTES:
            raise DecisionPayloadError(f"decision_payload exceeds the {_DECISION_PAYLOAD_MAX_BYTES} byte limit")

    @staticmethod
    def _base_audit_payload(gate: HitlClaim, **extra: Any) -> dict[str, Any]:
        """Common audit event payload fields for a HITL gate decision.

        ``client_type`` (FAR-611) is included only when the caller knows the
        credential kind — internal callers' payloads stay unchanged (no
        ``client_type`` key at all, not a null one).

        ``answer_kind`` / ``answer_option_id`` (FAR-860) are included when the
        decision carries a response_contract answer — making the choice
        queryable in the audit log.
        """
        client_type = extra.pop("client_type", None)
        answer = extra.pop("answer", None)
        payload: dict[str, Any] = {
            "pipeline_run_id": str(gate.run_id),
            "node_id": gate.review_id,
            "decision": gate.decision,
            "team_id": str(gate.required_team_id) if gate.required_team_id else None,
        }
        # FAR-2837: expose WHAT was approved, not only who approved it — the
        # governance revision the gate was raised for and this decision is
        # bound to (the composite digest of the run's input hash and the
        # governance-content fingerprint of its frozen snapshot, FAR-3694).
        # Omitted when NULL (legacy gate / unresolvable run) rather than
        # emitting a misleading null; the audit record then simply carries no
        # revision claim.
        revision = getattr(gate, "revision", None)
        if isinstance(revision, str) and revision:
            payload["revision"] = revision
        if client_type is not None:
            payload["client_type"] = client_type
        if isinstance(answer, dict):
            answer_kind = answer.get("kind")
            answer_option_id = answer.get("option_id")
            if isinstance(answer_kind, str) and answer_kind:
                payload["answer_kind"] = answer_kind
            if isinstance(answer_option_id, str) and answer_option_id:
                payload["answer_option_id"] = answer_option_id
        payload.update(extra)
        return payload

    @staticmethod
    async def _run_sweep_alarm(
        session: AsyncSession,
        *,
        org_id: uuid.UUID,
        actor_id: uuid.UUID | None,
        gate: HitlClaim,
    ) -> None:
        """FAR-611: run the approve-sweep anomaly alarm, failure-isolated.

        The alarm function is itself no-throw by contract (only
        ``asyncio.CancelledError`` propagates); this guard is defense in depth
        so a defect in the alarm seam can never fail the human's decision.
        """
        try:
            await maybe_alarm_approve_sweep(session, org_id=org_id, actor_id=actor_id, gate=gate)
        except asyncio.CancelledError:
            raise
        except Exception:
            _log.warning(
                "hitl_manager.sweep_alarm_failed",
                extra={"org_id": str(org_id), "actor": str(actor_id) if actor_id else None},
            )

    async def _append_run_scoped_decision_evidence(
        self,
        session: AsyncSession,
        gate: HitlClaim,
        *,
        org_id: uuid.UUID,
        actor_id: uuid.UUID | None,
        client_type: str | None,
        outcome: str,
        output_modified: bool = False,
        required_approvals: int | None = REQUIRED_APPROVALS,
    ) -> None:
        """Append the run-scoped ``hitl.gate_decided`` evidence event (FAR-3152).

        This is the single emission point for the human decision outcomes
        (approve / approve-with-modification / reject / deliver-manual all route
        the audit write through ``_log_audit_and_deliver``; the manual-output
        submit path routes through approve with an explicit ``manual_output``
        signal). The event is scoped to the RUN (``resource_type="run"``,
        ``resource_id=gate.run_id``) so it lands in the run's signed evidence
        pack -- unlike the existing ``hitl_claim``-scoped events, which the run
        pack never collected.

        ``outcome``, ``output_modified`` and ``required_approvals`` are supplied
        EXPLICITLY by the call site: the claim row records a decision, not the
        terminal outcome (a manual-output submission is an ``approved`` row with
        a ``manual_output_submitted`` outcome and no approval count).

        Appended inside the decision transaction beside the existing events: a
        failure here rolls the decision back with the rest (fail closed), so the
        evidence and the decision are never half-recorded. ``client_type`` is the
        credential class from the caller; the actor's display name is resolved
        best-effort (a lookup failure leaves it ``None``, never blocks the
        decision).
        """
        actor_display_name = await resolve_actor_display_name(session, actor_id)
        payload = gate_decision_evidence_payload(
            gate,
            outcome=outcome,
            output_modified=output_modified,
            actor_account_id=actor_id,
            actor_display_name=actor_display_name,
            credential_class=client_type,
            required_approvals=required_approvals,
        )
        await append_audit_event(
            session,
            org_id=org_id,
            event_type=RUN_EVIDENCE_EVENT_TYPE,
            actor_user_id=actor_id,
            resource_type="run",
            resource_id=gate.run_id,
            payload_json=payload,
        )

    async def _log_audit_and_deliver(
        self,
        session: AsyncSession,
        gate: HitlClaim,
        *,
        org_id: uuid.UUID,
        actor_id: uuid.UUID | None,
        events: list[tuple[str, dict[str, Any]]],
        client_type: str | None = None,
        outcome: str,
        output_modified: bool = False,
        required_approvals: int | None = REQUIRED_APPROVALS,
    ) -> None:
        """Log audit events, mark delivered, and flush.

        The event payloads are built by the callers (which own the optional
        ``client_type`` enrichment, FAR-611) via ``_base_audit_payload``.

        FAR-3152: the run-scoped ``hitl.gate_decided`` evidence event is appended
        FIRST (so its account-id/display-name lookup never perturbs the per-
        decision event ordering) and rides the same decision transaction. Its
        terminal ``outcome``, modification flag and approval count are supplied
        explicitly by the caller.

        On failure, the original session transaction is in a broken state,
        so the decision rolls back along with the audit events — preventing
        half-completed operations.  The failure is logged with the event type
        that failed, for operators to investigate.
        """
        # The run-scoped evidence event is appended first; if it is the one that
        # fails, that is the event type the rollback log must name.
        failing_event_type = RUN_EVIDENCE_EVENT_TYPE
        try:
            await self._append_run_scoped_decision_evidence(
                session,
                gate,
                org_id=org_id,
                actor_id=actor_id,
                client_type=client_type,
                outcome=outcome,
                output_modified=output_modified,
                required_approvals=required_approvals,
            )
            for event_type, payload in events:
                failing_event_type = event_type
                await append_audit_event(
                    session,
                    org_id=org_id,
                    event_type=event_type,
                    actor_user_id=actor_id,
                    resource_type="hitl_claim",
                    resource_id=gate.id,
                    payload_json=payload,
                )
            if gate.decision != _DECISION_REJECTED:
                gate.delivered_at = datetime.now(UTC)
            await session.flush()
        except asyncio.CancelledError:
            raise
        except Exception:
            _log.exception("Failed to log audit event %s for claim %s", failing_event_type, gate.id)
            raise
