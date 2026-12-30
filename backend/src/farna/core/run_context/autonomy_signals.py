"""Evidence-driven autonomy signal evaluator (ADR 062 S2 + S3).

Computes the four autonomy-gating signals per pipeline over a rolling window
and, under the ``autonomy_gating`` flag, enforces automatic demotion (S3):

* **Demotion is enforced** (ADR 062 §1, §3): a tripped demotion rule lowers the
  pipeline's ``earned_autonomy_level`` by exactly one step (floor
  ``manual_approval``) and appends a ``pipeline.autonomy_demoted`` audit event
  carrying the full evidence snapshot. The write stamps
  ``earned_autonomy_updated_at``; the audit payload records ``demoted_at`` and
  ``cooldown_days`` so S4 can read the cooldown timer. Because the HITL gate
  reads the live earned level (S1), the demotion bites in-flight runs at their
  next gate — it never aborts a run.
* **Promotion stays shadow-only** until S4: a promotion decision appends
  ``pipeline.autonomy_promotion_shadowed`` and changes no state.
* **Idempotency**: incidents already covered by the latest automatic demotion
  for the same pipeline, policy hash and decision must not double-demote. Each
  automatic demotion records the current triggering incident identities
  (namespaced per signal: budget-exhausted feedback ids, current-window
  drifting run ids, or escape run ids with their trigger categories) and a
  monotonic ``covered_incident_identities`` set (the union of every identity
  covered by prior automatic demotions under the same policy hash). An
  evaluation suppresses the demotion — no state change, no audit event, no
  notification — when every current triggering identity is already covered,
  regardless of rolling-window attrition, set shrinkage or partial signal
  retreat. Any new triggering identity (a new incident, or a new trigger
  category on an existing escape run) demotes again and extends the covered
  set; a policy-hash change starts a fresh covered set so the new policy can
  re-evaluate. The audit payload also carries an ``evidence_fingerprint`` for
  evidence identity (what evidence was seen), but it is not the idempotency
  guard.
* **Concurrency**: evaluation takes a ``SELECT ... FOR UPDATE`` lock on the
  pipeline row before reading the earned level or the latest covered incident
  set, so two concurrent evaluations for the same triggering incidents
  serialise and the second observes the first's committed demotion and skips.
  The evaluation transaction is bounded with
  ``set_mutation_row_lock_timeout`` before the lock so a contended pipeline
  row raises SQLSTATE 55P03 instead of waiting indefinitely.
* **Flag OFF** leaves behaviour unchanged: the entry point skips evaluation
  entirely (no state change, no events, no notifications).

The four signals (no raw pass rate — ADR 062 §4):

* ``persistent_guardrail_violations`` — guardrail violations that survive the
  full retry/self-correction budget (the FAR-217 corrected-pass view's
  ``budget_exhausted`` verdict over the single-node correction trail);
* ``evasion_drift`` — the scorecard's errored / unexpected-skip band compared
  against the preceding baseline window;
* ``escapes_on_bypassed_gates`` — a run whose ``run.autonomy_level_applied``
  gate outcome was ``skipped`` or ``auto_approved`` that later got a failure
  ``FeedbackRecord``, a correction run, or a downstream check/eval ``block``
  (the autonomy-study §6 defect-escape derivation);
* ``human_rejection_rate_on_fired_gates`` — rejection rate over decided
  ``fired`` gates; promotion eligibility only.

A **raw pass rate is never an input** (ADR 062 §4: retries inflate pass rates;
Goodhart). Every rule carries a minimum sample size and does nothing below it;
when no rule has enough evidence the report's ``decision`` is explicitly
``insufficient_evidence``.

Flag gating (ADR 062 §6): behind the default-OFF ``autonomy_gating`` flag the
enforced path emits ``pipeline.autonomy_demoted`` (demotion) or the shadow
proposal ``pipeline.autonomy_promotion_shadowed``. With the flag off no
evaluation runs at all. The pure shadow decision/event builders remain for the
reported ``PipelineSignalReport`` and the S2 shadow tests (mode ``shadow``).

The policy schema (windows, thresholds, sample minimums, cooldown, hysteresis
count) lives in the PR-gated guardrail config-as-code set
(:class:`farna.core.guardrails.config.AutonomyPolicy`), hashed and
snapshot-pinned; the evaluator reads the APPLIED pin's policy.

Wiring
------
* after run terminalization — ``executor_parts.finalize._run_post_finalize_side_effects``
  calls :func:`run_autonomy_shadow_evaluation`;
* periodic sweep — the ``autonomy_shadow_sweep`` SAQ system cron calls
  :func:`sweep_autonomy_shadow_evaluations`.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import Any, cast

import sqlalchemy as sa

from farna.core.analytics.guardrails import (
    _AI_CORRECTION_HANDLER_TYPES,
    _EVENT_CORRECTION_ESCALATED,
    _VERDICT_BUDGET_EXHAUSTED,
    evasion_drift_indicator,
    json_int_field,
    json_text_field,
    rate_ratio,
)
from farna.core.guardrails.config import (
    AutonomyPolicy,
    GuardrailPin,
    hash_autonomy_policy,
    pin_autonomy_policy,
)
from farna.core.pipeline_engine.error_codes import expand_code_variants
from farna.core.run_context.autonomy import (
    AUTONOMY_GATING_FLAG,
    AutonomyLevel,
    autonomy_level_rank,
)
from farna.core.run_context.autonomy_telemetry import (
    AUTONOMY_LEVEL_APPLIED,
    GATE_OUTCOME_AUTO_APPROVED,
    GATE_OUTCOME_FIRED,
    GATE_OUTCOME_SKIPPED,
)
from farna.db.models.audit_event import AuditEvent
from farna.db.models.feedback_record import FeedbackRecord
from farna.db.models.hitl_claim import HitlClaim
from farna.db.models.pipeline import Pipeline
from farna.db.models.policy_gate_decision import PolicyGateDecision
from farna.db.models.run import Run

_log = logging.getLogger(__name__)

# Audit event types (ADR 062 §6-§7).
AUTONOMY_DEMOTED = "pipeline.autonomy_demoted"
AUTONOMY_DEMOTION_SHADOWED = "pipeline.autonomy_demotion_shadowed"
AUTONOMY_PROMOTION_SHADOWED = "pipeline.autonomy_promotion_shadowed"

# The four signal names (stable keys in the evidence snapshot).
SIGNAL_PERSISTENT_VIOLATIONS = "persistent_guardrail_violations"
SIGNAL_EVASION_DRIFT = "evasion_drift"
SIGNAL_ESCAPES = "escapes_on_bypassed_gates"
SIGNAL_HUMAN_REJECTION = "human_rejection_rate_on_fired_gates"

DEMOTION_SIGNALS: tuple[str, ...] = (
    SIGNAL_PERSISTENT_VIOLATIONS,
    SIGNAL_EVASION_DRIFT,
    SIGNAL_ESCAPES,
)

DECISION_DEMOTION = "demotion"
DECISION_PROMOTION = "promotion"
DECISION_NO_ACTION = "no_action"
DECISION_INSUFFICIENT = "insufficient_evidence"

MODE_SHADOW = "shadow"
MODE_ENFORCED = "enforced"

# Bounded notification dispatch in the post-commit tail (matches the alert
# sweeps' bound). A failed/slow notification is logged and never rolls back
# the demotion.
_NOTIFY_TIMEOUT_SECONDS = 10.0

_BYPASS_OUTCOMES = (GATE_OUTCOME_SKIPPED, GATE_OUTCOME_AUTO_APPROVED)
_RESOURCE_FEEDBACK = "feedback"
_RESOURCE_RUN = "run"
_RESOURCE_PIPELINE = "pipeline"
_ACTION_BLOCK = "block"
_HUMAN_DECISION_APPROVED = "approved"
_HUMAN_DECISION_REJECTED = "rejected"
_HUMAN_DECISIONS = (_HUMAN_DECISION_APPROVED, _HUMAN_DECISION_REJECTED)

_LEVEL_BY_RANK: dict[int, AutonomyLevel] = {
    0: AutonomyLevel.MANUAL_APPROVAL,
    1: AutonomyLevel.NOTIFY_ON_COMPLETE,
    2: AutonomyLevel.FULLY_AUTONOMOUS,
}


@dataclass(frozen=True)
class SignalEvaluation:
    """One signal's computed value and whether its rule fired.

    ``rule_fired`` for the three demotion signals means "demote"; for the
    promotion-eligibility signal (human rejection rate) it means "eligible to
    promote". A below-minimum sample ALWAYS leaves ``rule_fired`` False and
    ``sufficient_evidence`` False — the rule is a no-op.
    """

    name: str
    value: float | None
    sample_size: int
    minimum_sample_size: int
    sufficient_evidence: bool
    rule_fired: bool
    threshold: float | None = None
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "value": self.value,
            "sample_size": self.sample_size,
            "minimum_sample_size": self.minimum_sample_size,
            "sufficient_evidence": self.sufficient_evidence,
            "rule_fired": self.rule_fired,
            "threshold": self.threshold,
            "details": dict(self.details),
        }


@dataclass(frozen=True)
class SignalCounts:
    """Raw per-pipeline counts gathered over one rolling window.

    Pure inputs to :func:`evaluate_signal_rules`; no raw pass rate is present
    by construction. ``incident_identities`` maps each demotion signal to the
    sorted identity of its triggering incidents (budget-exhausted feedback
    ids, current-window drifting run ids, or ``run-id:category`` escape
    strings) so the idempotency guard tracks incidents rather than
    rolling-window counts.
    """

    corrections_total: int = 0
    budget_exhausted: int = 0
    evasion_guarded_runs: int = 0
    evasion_bound: int = 0
    evasion_errored: int = 0
    evasion_unexpected_skips: int = 0
    baseline_bound: int = 0
    baseline_errored: int = 0
    bypassed_runs: int = 0
    escape_runs: int = 0
    escape_feedback: int = 0
    escape_correction: int = 0
    escape_blocked: int = 0
    fired_gate_decisions: int = 0
    fired_gate_rejections: int = 0
    incident_identities: dict[str, tuple[str, ...]] = field(default_factory=dict)


@dataclass(frozen=True)
class PipelineSignalReport:
    """The evaluated signals plus the decision for one pipeline.

    Serves both the S2 shadow report and the S3 enforced-demotion report (a
    demotion decision under ``autonomy_gating`` carries ``demotion_applied``).
    """

    pipeline_id: uuid.UUID
    window_start: datetime
    window_end: datetime
    policy: AutonomyPolicy
    policy_hash: str
    signals: dict[str, SignalEvaluation]
    decision: str
    triggering_signals: list[str]
    current_level: str
    proposed_level: str | None
    ceiling: str
    mode: str = MODE_SHADOW
    demotion_applied: bool = False
    pipeline_name: str | None = None
    owner_team_id: uuid.UUID | None = None
    reliability_owner_id: uuid.UUID | None = None
    incident_identities: dict[str, tuple[str, ...]] = field(default_factory=dict)

    @property
    def event_type(self) -> str | None:
        """The audit event for this decision, or None when no event.

        In shadow mode a demotion decision emits the shadow event. In enforced
        mode a demotion emits ``pipeline.autonomy_demoted`` only when it was
        actually applied (an idempotent/fence skip or the floor emits nothing);
        promotion remains the shadow proposal event.
        """
        if self.decision == DECISION_DEMOTION:
            if self.mode == MODE_ENFORCED:
                return AUTONOMY_DEMOTED if self.demotion_applied else None
            return AUTONOMY_DEMOTION_SHADOWED
        if self.decision == DECISION_PROMOTION:
            return AUTONOMY_PROMOTION_SHADOWED
        return None

    def primary_sample_size(self) -> int:
        """The sample size of the first triggering signal (else the max)."""
        if self.triggering_signals:
            first = self.signals.get(self.triggering_signals[0])
            if first is not None:
                return first.sample_size
        return max((signal.sample_size for signal in self.signals.values()), default=0)

    def evidence_snapshot(self) -> dict[str, Any]:
        """The evidence snapshot recorded on a demotion or shadow audit event."""
        return {
            "pipeline_id": str(self.pipeline_id),
            "mode": self.mode,
            "decision": self.decision,
            "triggering_signals": list(self.triggering_signals),
            "signals": {name: signal.to_dict() for name, signal in self.signals.items()},
            "window": {
                "days": self.policy.rolling_window_days,
                "start": self.window_start.isoformat(),
                "end": self.window_end.isoformat(),
            },
            "sample_size": self.primary_sample_size(),
            "policy_hash": self.policy_hash,
            "current_level": self.current_level,
            "proposed_level": self.proposed_level,
            "ceiling": self.ceiling,
            "cooldown_days": self.policy.cooldown_days,
            "hysteresis_clean_gates": self.policy.hysteresis_clean_gates,
        }


# ---------------------------------------------------------------------------
# Pure signal rules (unit-testable without a DB)
# ---------------------------------------------------------------------------


def _evaluate_persistent_violations(counts: SignalCounts, policy: AutonomyPolicy) -> SignalEvaluation:
    """Persistent guardrail violations: budget-exhausted corrections / total."""
    minimum = policy.sample_minimums.persistent_violation_corrections
    sample = counts.corrections_total
    sufficient = sample >= minimum
    value = rate_ratio(counts.budget_exhausted, sample)
    threshold = policy.thresholds.persistent_violation_rate
    fired = bool(sufficient and value is not None and value >= threshold)
    return SignalEvaluation(
        name=SIGNAL_PERSISTENT_VIOLATIONS,
        value=value,
        sample_size=sample,
        minimum_sample_size=minimum,
        sufficient_evidence=sufficient,
        rule_fired=fired,
        threshold=threshold,
        details={
            "budget_exhausted": counts.budget_exhausted,
            "corrections_total": counts.corrections_total,
        },
    )


def _evaluate_evasion_drift(counts: SignalCounts, policy: AutonomyPolicy) -> SignalEvaluation:
    """Evasion drift: the scorecard's errored/unexpected-skip band."""
    minimum = policy.sample_minimums.evasion_guarded_runs
    sample = counts.evasion_guarded_runs
    sufficient = sample >= minimum
    current_rate = rate_ratio(counts.evasion_errored, counts.evasion_bound)
    baseline_rate = rate_ratio(counts.baseline_errored, counts.baseline_bound)
    drift, indicator = evasion_drift_indicator(
        counts.evasion_unexpected_skips,
        current_rate,
        baseline_rate,
        margin=policy.thresholds.evasion_drift_margin,
    )
    fired = bool(sufficient and drift)
    return SignalEvaluation(
        name=SIGNAL_EVASION_DRIFT,
        value=current_rate,
        sample_size=sample,
        minimum_sample_size=minimum,
        sufficient_evidence=sufficient,
        rule_fired=fired,
        threshold=policy.thresholds.evasion_drift_margin,
        details={
            "current_errored_rate": current_rate,
            "baseline_errored_rate": baseline_rate,
            "unexpected_skips": counts.evasion_unexpected_skips,
            "drift_indicator": indicator,
        },
    )


def _evaluate_escapes(counts: SignalCounts, policy: AutonomyPolicy) -> SignalEvaluation:
    """Escapes on bypassed gates: escaped runs / bypassed runs."""
    minimum = policy.sample_minimums.escape_bypassed_runs
    sample = counts.bypassed_runs
    sufficient = sample >= minimum
    value = rate_ratio(counts.escape_runs, sample)
    threshold = policy.thresholds.escape_rate
    fired = bool(sufficient and value is not None and value >= threshold)
    return SignalEvaluation(
        name=SIGNAL_ESCAPES,
        value=value,
        sample_size=sample,
        minimum_sample_size=minimum,
        sufficient_evidence=sufficient,
        rule_fired=fired,
        threshold=threshold,
        details={
            "escape_runs": counts.escape_runs,
            "bypassed_runs": counts.bypassed_runs,
            "escape_feedback": counts.escape_feedback,
            "escape_correction_run": counts.escape_correction,
            "escape_downstream_block": counts.escape_blocked,
        },
    )


def _evaluate_human_rejection(counts: SignalCounts, policy: AutonomyPolicy) -> SignalEvaluation:
    """Human rejection rate on fired gates (promotion eligibility only)."""
    minimum = policy.sample_minimums.fired_gate_decisions
    sample = counts.fired_gate_decisions
    sufficient = sample >= minimum
    value = rate_ratio(counts.fired_gate_rejections, sample)
    threshold = policy.thresholds.human_rejection_rate
    eligible = bool(sufficient and value is not None and value <= threshold)
    return SignalEvaluation(
        name=SIGNAL_HUMAN_REJECTION,
        value=value,
        sample_size=sample,
        minimum_sample_size=minimum,
        sufficient_evidence=sufficient,
        rule_fired=eligible,
        threshold=threshold,
        details={
            "rejections": counts.fired_gate_rejections,
            "decided_fired_gates": counts.fired_gate_decisions,
        },
    )


def _decide_shadow_action(signals: dict[str, SignalEvaluation]) -> tuple[str, list[str]]:
    """Map the evaluated signals to the shadow decision + triggering signals."""
    triggered = [name for name in DEMOTION_SIGNALS if signals[name].rule_fired]
    if triggered:
        return DECISION_DEMOTION, triggered
    if signals[SIGNAL_HUMAN_REJECTION].rule_fired:
        return DECISION_PROMOTION, [SIGNAL_HUMAN_REJECTION]
    if all(not signal.sufficient_evidence for signal in signals.values()):
        return DECISION_INSUFFICIENT, []
    return DECISION_NO_ACTION, []


def evaluate_signal_rules(counts: SignalCounts, policy: AutonomyPolicy) -> tuple[dict[str, SignalEvaluation], str, list[str]]:
    """Evaluate the four rules from *counts* under *policy* (pure)."""
    signals = {
        SIGNAL_PERSISTENT_VIOLATIONS: _evaluate_persistent_violations(counts, policy),
        SIGNAL_EVASION_DRIFT: _evaluate_evasion_drift(counts, policy),
        SIGNAL_ESCAPES: _evaluate_escapes(counts, policy),
        SIGNAL_HUMAN_REJECTION: _evaluate_human_rejection(counts, policy),
    }
    decision, triggering = _decide_shadow_action(signals)
    return signals, decision, triggering


# ---------------------------------------------------------------------------
# SQL statement builders (explicit org predicate = primary isolation control)
# ---------------------------------------------------------------------------


def _build_corrections_total_stmt(
    org_id: uuid.UUID,
    pipeline_id: uuid.UUID,
    window_start: datetime,
    window_end: datetime,
) -> sa.Select[*tuple[Any, ...]]:
    return (
        sa.select(sa.func.count().label("corrections_total"))
        .select_from(FeedbackRecord)
        .join(Run, Run.id == FeedbackRecord.run_id)
        .where(
            FeedbackRecord.organisation_id == org_id,
            Run.organisation_id == org_id,
            Run.pipeline_id == pipeline_id,
            FeedbackRecord.feedback_handler_type.in_(_AI_CORRECTION_HANDLER_TYPES),
            FeedbackRecord.created_at >= window_start,
            FeedbackRecord.created_at <= window_end,
        )
    )


def _budget_exhausted_predicates(
    dialect: str,
    org_id: uuid.UUID,
    pipeline_id: uuid.UUID,
    window_start: datetime,
    window_end: datetime,
) -> tuple[Any, ...]:
    return (
        AuditEvent.organisation_id == org_id,
        AuditEvent.event_type == _EVENT_CORRECTION_ESCALATED,
        AuditEvent.resource_type == _RESOURCE_FEEDBACK,
        FeedbackRecord.organisation_id == org_id,
        Run.organisation_id == org_id,
        Run.pipeline_id == pipeline_id,
        AuditEvent.created_at >= window_start,
        AuditEvent.created_at <= window_end,
        json_text_field(AuditEvent.payload_json, "verdict", dialect) == _VERDICT_BUDGET_EXHAUSTED,
    )


def _build_budget_exhausted_stmt(
    dialect: str,
    org_id: uuid.UUID,
    pipeline_id: uuid.UUID,
    window_start: datetime,
    window_end: datetime,
) -> sa.Select[*tuple[Any, ...]]:
    return sa.select(sa.func.count().label("budget_exhausted")).select_from(AuditEvent).join(FeedbackRecord, FeedbackRecord.id == AuditEvent.resource_id).join(Run, Run.id == FeedbackRecord.run_id).where(*_budget_exhausted_predicates(dialect, org_id, pipeline_id, window_start, window_end))


def _build_budget_exhausted_ids_stmt(
    dialect: str,
    org_id: uuid.UUID,
    pipeline_id: uuid.UUID,
    window_start: datetime,
    window_end: datetime,
) -> sa.Select[*tuple[Any, ...]]:
    return (
        sa.select(AuditEvent.resource_id.label("feedback_id")).distinct().select_from(AuditEvent).join(FeedbackRecord, FeedbackRecord.id == AuditEvent.resource_id).join(Run, Run.id == FeedbackRecord.run_id).where(*_budget_exhausted_predicates(dialect, org_id, pipeline_id, window_start, window_end))
    )


def _build_evasion_window_stmt(
    dialect: str,
    org_id: uuid.UUID,
    pipeline_id: uuid.UUID,
    window_start: datetime,
    window_end: datetime,
) -> sa.Select[*tuple[Any, ...]]:
    g = Run.guardrail_summary_json
    bound = json_int_field(g, "bound", dialect)
    return (
        sa.select(
            sa.func.sum(sa.case((bound > 0, 1), else_=0)).label("guarded_runs"),
            sa.func.coalesce(sa.func.sum(bound), 0).label("bound_total"),
            sa.func.coalesce(sa.func.sum(json_int_field(g, "errored", dialect)), 0).label("errored_total"),
            sa.func.coalesce(sa.func.sum(json_int_field(g, "unexpected_skips", dialect)), 0).label("unexpected_skips_total"),
        )
        .select_from(Run)
        .where(
            Run.organisation_id == org_id,
            Run.pipeline_id == pipeline_id,
            Run.guardrail_summary_json.is_not(None),
            Run.created_at >= window_start,
            Run.created_at <= window_end,
        )
    )


def _build_evasion_incident_runs_stmt(
    dialect: str,
    org_id: uuid.UUID,
    pipeline_id: uuid.UUID,
    window_start: datetime,
    window_end: datetime,
) -> sa.Select[*tuple[Any, ...]]:
    g = Run.guardrail_summary_json
    return (
        sa.select(Run.id.label("run_id"))
        .select_from(Run)
        .where(
            Run.organisation_id == org_id,
            Run.pipeline_id == pipeline_id,
            Run.guardrail_summary_json.is_not(None),
            Run.created_at >= window_start,
            Run.created_at <= window_end,
            sa.or_(
                json_int_field(g, "errored", dialect) > 0,
                json_int_field(g, "unexpected_skips", dialect) > 0,
            ),
        )
    )


def _build_bypassed_runs_subquery(
    dialect: str,
    org_id: uuid.UUID,
    pipeline_id: uuid.UUID,
    window_start: datetime,
    window_end: datetime,
) -> Any:
    return (
        sa.select(
            AuditEvent.resource_id.label("run_id"),
            sa.func.min(AuditEvent.created_at).label("first_at"),
        )
        .select_from(AuditEvent)
        .join(Run, Run.id == AuditEvent.resource_id)
        .where(
            AuditEvent.organisation_id == org_id,
            AuditEvent.event_type == AUTONOMY_LEVEL_APPLIED,
            AuditEvent.resource_type == _RESOURCE_RUN,
            Run.organisation_id == org_id,
            Run.pipeline_id == pipeline_id,
            AuditEvent.created_at >= window_start,
            AuditEvent.created_at <= window_end,
            json_text_field(AuditEvent.payload_json, "gate_outcome", dialect).in_(_BYPASS_OUTCOMES),
        )
        .group_by(AuditEvent.resource_id)
        .subquery()
    )


def _build_escape_selects(
    org_id: uuid.UUID,
    bypassed: Any,
) -> tuple[sa.Select[*tuple[Any, ...]], sa.Select[*tuple[Any, ...]], sa.Select[*tuple[Any, ...]], sa.Select[*tuple[Any, ...]]]:
    """Four DISTINCT run-id selects for the bypassed-run escape conditions."""
    feedback_ids = (
        sa.select(bypassed.c.run_id.label("run_id"))
        .distinct()
        .select_from(bypassed)
        .join(FeedbackRecord, FeedbackRecord.run_id == bypassed.c.run_id)
        .where(
            FeedbackRecord.organisation_id == org_id,
            FeedbackRecord.created_at >= bypassed.c.first_at,
        )
    )
    correction_ids = (
        sa.select(bypassed.c.run_id.label("run_id"))
        .distinct()
        .select_from(bypassed)
        .join(FeedbackRecord, FeedbackRecord.run_id == bypassed.c.run_id)
        .where(
            FeedbackRecord.organisation_id == org_id,
            FeedbackRecord.created_at >= bypassed.c.first_at,
            FeedbackRecord.correction_run_id.is_not(None),
        )
    )
    policy_block_ids = (
        sa.select(bypassed.c.run_id.label("run_id"))
        .distinct()
        .select_from(bypassed)
        .join(PolicyGateDecision, PolicyGateDecision.run_id == bypassed.c.run_id)
        .where(
            PolicyGateDecision.organisation_id == org_id,
            PolicyGateDecision.resolved_action == _ACTION_BLOCK,
            PolicyGateDecision.created_at >= bypassed.c.first_at,
        )
    )
    blocked_run_ids = (
        sa.select(bypassed.c.run_id.label("run_id"))
        .distinct()
        .select_from(bypassed)
        .join(Run, Run.id == bypassed.c.run_id)
        .where(
            Run.organisation_id == org_id,
            Run.error_code.in_(sorted(expand_code_variants("check.blocked"))),
        )
    )
    return feedback_ids, correction_ids, policy_block_ids, blocked_run_ids


def _build_fired_gate_decisions_stmt(
    dialect: str,
    org_id: uuid.UUID,
    pipeline_id: uuid.UUID,
    window_start: datetime,
    window_end: datetime,
) -> sa.Select[*tuple[Any, ...]]:
    review_id_expr = json_text_field(AuditEvent.payload_json, "review_id", dialect)
    gate_outcome_expr = json_text_field(AuditEvent.payload_json, "gate_outcome", dialect)
    return (
        sa.select(
            sa.func.count(sa.func.distinct(HitlClaim.id)).label("decided_total"),
            sa.func.count(sa.func.distinct(sa.case((HitlClaim.decision == _HUMAN_DECISION_REJECTED, HitlClaim.id), else_=None))).label("rejected_total"),
        )
        .select_from(AuditEvent)
        .join(
            HitlClaim,
            sa.and_(HitlClaim.run_id == AuditEvent.resource_id, HitlClaim.review_id == review_id_expr),
        )
        .where(
            AuditEvent.organisation_id == org_id,
            AuditEvent.event_type == AUTONOMY_LEVEL_APPLIED,
            AuditEvent.resource_type == _RESOURCE_RUN,
            AuditEvent.created_at >= window_start,
            AuditEvent.created_at <= window_end,
            gate_outcome_expr == GATE_OUTCOME_FIRED,
            HitlClaim.organisation_id == org_id,
            HitlClaim.pipeline_id == pipeline_id,
            HitlClaim.decision.in_(_HUMAN_DECISIONS),
            HitlClaim.decided_by.is_not(None),
        )
    )


# ---------------------------------------------------------------------------
# DB gathering + evaluation + shadow emission
# ---------------------------------------------------------------------------


def _int_scalar(result: Any) -> int:
    value = result.scalar()
    return int(value or 0)


async def _gather_signal_counts(
    session: Any,
    *,
    org_id: uuid.UUID,
    pipeline_id: uuid.UUID,
    policy: AutonomyPolicy,
    window_start: datetime,
    window_end: datetime,
    dialect: str,
) -> SignalCounts:
    corrections_total = _int_scalar(await session.execute(_build_corrections_total_stmt(org_id, pipeline_id, window_start, window_end)))
    budget_exhausted = _int_scalar(await session.execute(_build_budget_exhausted_stmt(dialect, org_id, pipeline_id, window_start, window_end)))
    budget_exhausted_ids = tuple(sorted({str(value) for value in (await session.execute(_build_budget_exhausted_ids_stmt(dialect, org_id, pipeline_id, window_start, window_end))).scalars()}))

    current_evasion = (await session.execute(_build_evasion_window_stmt(dialect, org_id, pipeline_id, window_start, window_end))).one()
    evasion_incident_ids = tuple(sorted({str(value) for value in (await session.execute(_build_evasion_incident_runs_stmt(dialect, org_id, pipeline_id, window_start, window_end))).scalars()}))
    baseline_days = max(min(policy.rolling_window_days, policy.baseline_window_days), 1)
    baseline_start = window_start - timedelta(days=baseline_days)
    baseline_evasion = (await session.execute(_build_evasion_window_stmt(dialect, org_id, pipeline_id, baseline_start, window_start))).one()

    bypassed = _build_bypassed_runs_subquery(dialect, org_id, pipeline_id, window_start, window_end)
    bypassed_runs = _int_scalar(await session.execute(sa.select(sa.func.count()).select_from(bypassed)))
    feedback_ids, correction_ids, policy_block_ids, blocked_run_ids = _build_escape_selects(org_id, bypassed)
    feedback_escape = {str(run_id) for run_id in (await session.execute(sa.select(feedback_ids.subquery().c.run_id))).scalars()}
    correction_escape = {str(run_id) for run_id in (await session.execute(sa.select(correction_ids.subquery().c.run_id))).scalars()}
    policy_block_escape = {str(run_id) for run_id in (await session.execute(sa.select(policy_block_ids.subquery().c.run_id))).scalars()}
    downstream_block_escape = {str(run_id) for run_id in (await session.execute(sa.select(blocked_run_ids.subquery().c.run_id))).scalars()}
    escape_runs = len(feedback_escape | correction_escape | policy_block_escape | downstream_block_escape)
    escape_incident_identities = tuple(sorted({f"{run_id}:feedback" for run_id in feedback_escape} | {f"{run_id}:correction" for run_id in correction_escape} | {f"{run_id}:policy_block" for run_id in policy_block_escape} | {f"{run_id}:downstream_block" for run_id in downstream_block_escape}))

    fired_row = (await session.execute(_build_fired_gate_decisions_stmt(dialect, org_id, pipeline_id, window_start, window_end))).one()

    return SignalCounts(
        corrections_total=corrections_total,
        budget_exhausted=budget_exhausted,
        evasion_guarded_runs=int(current_evasion.guarded_runs or 0),
        evasion_bound=int(current_evasion.bound_total or 0),
        evasion_errored=int(current_evasion.errored_total or 0),
        evasion_unexpected_skips=int(current_evasion.unexpected_skips_total or 0),
        baseline_bound=int(baseline_evasion.bound_total or 0),
        baseline_errored=int(baseline_evasion.errored_total or 0),
        bypassed_runs=bypassed_runs,
        escape_runs=escape_runs,
        escape_feedback=len(feedback_escape),
        escape_correction=len(correction_escape),
        escape_blocked=len(policy_block_escape) + len(downstream_block_escape),
        fired_gate_decisions=int(fired_row.decided_total or 0),
        fired_gate_rejections=int(fired_row.rejected_total or 0),
        incident_identities={
            SIGNAL_PERSISTENT_VIOLATIONS: budget_exhausted_ids,
            SIGNAL_EVASION_DRIFT: evasion_incident_ids,
            SIGNAL_ESCAPES: escape_incident_identities,
        },
    )


def _aware_utc(moment: datetime | None) -> datetime:
    value = moment or datetime.now(UTC)
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def _autonomy_level(raw: Any, label: str) -> AutonomyLevel:
    if isinstance(raw, str) and raw:
        try:
            return AutonomyLevel(raw)
        except ValueError:
            _log.warning("autonomy_signals: invalid %s %r; falling back to manual_approval", label, raw)
    return AutonomyLevel.MANUAL_APPROVAL


def _pipeline_levels(pipeline: Pipeline) -> tuple[AutonomyLevel, AutonomyLevel]:
    """Return ``(current effective level, ceiling)`` for a pipeline row."""
    default = _autonomy_level(getattr(pipeline, "default_autonomy_level", None), "default_autonomy_level")
    ceiling_raw = getattr(pipeline, "max_autonomy_level", None)
    ceiling_candidate = _autonomy_level(ceiling_raw, "max_autonomy_level") if isinstance(ceiling_raw, str) and ceiling_raw else default
    ceiling = ceiling_candidate if autonomy_level_rank(ceiling_candidate) >= autonomy_level_rank(default) else default
    earned_raw = getattr(pipeline, "earned_autonomy_level", None)
    base = _autonomy_level(earned_raw, "earned_autonomy_level") if isinstance(earned_raw, str) and earned_raw else default
    current = base if autonomy_level_rank(base) <= autonomy_level_rank(ceiling) else ceiling
    return current, ceiling


def _proposed_level(decision: str, current: AutonomyLevel, ceiling: AutonomyLevel) -> str | None:
    rank = autonomy_level_rank(current)
    if decision == DECISION_DEMOTION:
        return _LEVEL_BY_RANK[max(rank - 1, 0)].value
    if decision == DECISION_PROMOTION:
        ceiling_rank = autonomy_level_rank(ceiling)
        return _LEVEL_BY_RANK[min(rank + 1, ceiling_rank)].value
    return None


def _triggering_incident_identities(report: PipelineSignalReport) -> tuple[str, ...]:
    """Deterministic namespaced identities of the current triggering incidents.

    Each identity is prefixed with its triggering signal name so identities
    from different signals cannot collide, and only the signals that currently
    triggered the decision contribute. Sorted for a stable persisted order.
    """
    identities: set[str] = set()
    for name in sorted(report.triggering_signals):
        for identity in report.incident_identities.get(name, ()):
            identities.add(f"{name}:{identity}")
    return tuple(sorted(identities))


def _evidence_fingerprint(report: PipelineSignalReport) -> str:
    """Stable evidence-identity fingerprint for the audit payload/notification.

    Depends ONLY on the pipeline id, the policy hash, the decision, the
    triggering signals and the incident identities of those triggering signals
    (budget-exhausted feedback ids, current-window drifting run ids, or escape
    run ids plus trigger category). Raw window counts, sample sizes, the moving
    window timestamps and non-triggering signals are excluded. This records
    WHAT evidence was seen; it is NOT the idempotency guard (the guard is the
    monotonic covered-incident set, so window attrition that shrinks the
    triggering set never re-arms a demotion). When a triggering signal carries
    no incident identity (synthetic unit reports), falls back to that signal's
    evidence payload so differing evidence still fingerprints differently.
    """
    triggering = list(report.triggering_signals)
    incident_identities: dict[str, list[str]] = {}
    fallback_evidence: dict[str, Any] = {}
    for name in sorted(triggering):
        identities = report.incident_identities.get(name)
        if identities:
            incident_identities[name] = sorted(identities)
            continue
        signal = report.signals.get(name)
        fallback_evidence[name] = signal.to_dict() if signal is not None else None
    canonical: dict[str, Any] = {
        "pipeline_id": str(report.pipeline_id),
        "policy_hash": report.policy_hash,
        "decision": report.decision,
        "triggering_signals": triggering,
        "triggering_incident_identities": incident_identities,
    }
    if fallback_evidence:
        canonical["triggering_evidence_fallback"] = fallback_evidence
    encoded = json.dumps(canonical, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


async def _latest_demotion_coverage(
    session: Any,
    *,
    org_id: uuid.UUID,
    pipeline_id: uuid.UUID,
    dialect: str,
) -> tuple[object, set[str]] | None:
    """Policy hash + covered incident identities of the latest AUTOMATIC demotion.

    Queries the latest ``pipeline.autonomy_demoted`` event carrying an
    ``evidence_fingerprint`` (manual demotions do not), then reads its policy
    hash and monotonic covered incident set. Falls back to the event's
    ``triggering_incident_identities`` when ``covered_incident_identities`` is
    absent (pre-coverage payloads). Returns None when no automatic demotion
    exists.
    """
    stmt = (
        sa.select(AuditEvent.payload_json)
        .where(
            AuditEvent.organisation_id == org_id,
            AuditEvent.event_type == AUTONOMY_DEMOTED,
            AuditEvent.resource_type == _RESOURCE_PIPELINE,
            AuditEvent.resource_id == pipeline_id,
            json_text_field(AuditEvent.payload_json, "evidence_fingerprint", dialect).is_not(None),
        )
        .order_by(AuditEvent.created_at.desc(), AuditEvent.id.desc())
        .limit(1)
    )
    payload = (await session.execute(stmt)).scalar_one_or_none()
    if not isinstance(payload, dict):
        return None
    policy_hash = payload.get("policy_hash")
    covered_raw = payload.get("covered_incident_identities")
    if not isinstance(covered_raw, list):
        covered_raw = payload.get("triggering_incident_identities")
    covered = {item for item in covered_raw if isinstance(item, str)} if isinstance(covered_raw, list) else set()
    return policy_hash, covered


def _event_payload(report: PipelineSignalReport, event_type: str) -> dict[str, Any]:
    """Payload for a shadow event (demotion-shadow or promotion-shadow)."""
    from farna.core.audit_logger.labels import SYSTEM_ACTOR, short_id

    snapshot = report.evidence_snapshot()
    direction = "demotion" if event_type == AUTONOMY_DEMOTION_SHADOWED else "promotion"
    if event_type == AUTONOMY_PROMOTION_SHADOWED:
        # Promotion remains a shadow proposal even when gating is enforced.
        snapshot["mode"] = MODE_SHADOW
    snapshot["actor"] = SYSTEM_ACTOR
    snapshot["summary"] = f"Autonomy {direction} shadowed for pipeline {short_id(report.pipeline_id) or 'unknown'} ({', '.join(report.triggering_signals) or 'no trigger'}; policy {report.policy_hash[:12]})"
    return snapshot


def _demotion_payload(
    report: PipelineSignalReport,
    *,
    fingerprint: str,
    triggering_incident_identities: tuple[str, ...],
    covered_incident_identities: tuple[str, ...],
    demoted_at: datetime,
    cooldown_until: datetime,
) -> dict[str, Any]:
    """Full evidence + decision payload for an enforced automatic demotion.

    Carries the complete evidence snapshot (signals/values/counts/window/sample
    size/policy hash), previous/new level, triggering signals, the current
    triggering incident identities and the monotonic covered incident set
    (the idempotency guard's persisted state), decision metadata, and the S4
    cooldown fields (``demoted_at``, ``cooldown_days``, ``cooldown_until``).
    """
    from farna.core.audit_logger.labels import SYSTEM_ACTOR, short_id

    snapshot = report.evidence_snapshot()
    snapshot["mode"] = MODE_ENFORCED
    snapshot["previous_level"] = report.current_level
    snapshot["new_level"] = report.proposed_level
    snapshot["direction"] = "demote"
    snapshot["demoted_at"] = demoted_at.isoformat()
    snapshot["cooldown_until"] = cooldown_until.isoformat()
    snapshot["evidence_fingerprint"] = fingerprint
    snapshot["triggering_incident_identities"] = list(triggering_incident_identities)
    snapshot["covered_incident_identities"] = list(covered_incident_identities)
    snapshot["decision_metadata"] = {
        "mode": MODE_ENFORCED,
        "triggering_signals": list(report.triggering_signals),
        "policy_hash": report.policy_hash,
        "evaluated_at": report.window_end.isoformat(),
        "demoted_at": demoted_at.isoformat(),
        "cooldown_days": report.policy.cooldown_days,
        "cooldown_until": cooldown_until.isoformat(),
        "evidence_fingerprint": fingerprint,
        "triggering_incident_identities": list(triggering_incident_identities),
        "covered_incident_identities": list(covered_incident_identities),
    }
    snapshot["actor"] = SYSTEM_ACTOR
    snapshot["summary"] = f"Autonomy demoted for pipeline {short_id(report.pipeline_id) or 'unknown'} ({report.current_level} -> {report.proposed_level}; {', '.join(report.triggering_signals) or 'no trigger'}; policy {report.policy_hash[:12]})"
    return snapshot


async def _apply_enforced_demotion(
    session: Any,
    report: PipelineSignalReport,
    *,
    org_id: uuid.UUID,
    pipeline_id: uuid.UUID,
    dialect: str,
    evaluated_at: datetime,
) -> PipelineSignalReport | None:
    from farna.core.audit_logger import append_audit_event
    from farna.db.crud.pipeline import set_earned_autonomy_level

    proposed = report.proposed_level
    if proposed is None or proposed == report.current_level:
        return report
    triggering_identities = _triggering_incident_identities(report)
    covered_identities: set[str] = set()
    prior_coverage = await _latest_demotion_coverage(
        session,
        org_id=org_id,
        pipeline_id=pipeline_id,
        dialect=dialect,
    )
    if prior_coverage is not None:
        prior_policy_hash, prior_covered = prior_coverage
        if prior_policy_hash == report.policy_hash:
            covered_identities = set(prior_covered)
            if set(triggering_identities).issubset(covered_identities):
                return report
    covered_identities.update(triggering_identities)
    covered_tuple = tuple(sorted(covered_identities))
    fingerprint = _evidence_fingerprint(report)
    updated = await set_earned_autonomy_level(
        session,
        org_id=org_id,
        pipeline_id=pipeline_id,
        level=proposed,
    )
    if updated is None:
        return None
    cooldown_until = evaluated_at + timedelta(days=report.policy.cooldown_days)
    payload = _demotion_payload(
        report,
        fingerprint=fingerprint,
        triggering_incident_identities=triggering_identities,
        covered_incident_identities=covered_tuple,
        demoted_at=evaluated_at,
        cooldown_until=cooldown_until,
    )
    await append_audit_event(
        session,
        org_id=org_id,
        event_type=AUTONOMY_DEMOTED,
        actor_user_id=None,
        resource_type=_RESOURCE_PIPELINE,
        resource_id=pipeline_id,
        payload_json=payload,
        request_id=None,
    )
    # ``dataclasses.replace`` already returns the concrete dataclass to mypy,
    # but SonarCloud only sees the stdlib's ``_DataclassInstance`` return type
    # (S5886/S5890). Cast for the analyser and tell mypy it is deliberate.
    return cast(  # type: ignore[redundant-cast]
        PipelineSignalReport,
        replace(report, demotion_applied=True),
    )


async def evaluate_pipeline_in_session(
    session: Any,
    *,
    org_id: uuid.UUID,
    pipeline_id: uuid.UUID,
    now: datetime | None = None,
    gating_enabled: bool = False,
) -> PipelineSignalReport | None:
    """Evaluate one pipeline inside *session* and apply/record the decision.

    ``gating_enabled=False`` (the default, used by direct S2 evaluator tests)
    keeps shadow behaviour: demotion and promotion decisions append their
    shadow events and change no state. ``gating_enabled=True`` (the flag-gated
    entry point) enforces a demotion decision: lower ``earned_autonomy_level``
    one step and append ``pipeline.autonomy_demoted`` (idempotently for
    incidents already covered by the latest automatic demotion); promotion
    stays a shadow proposal.
    """
    from farna.core.audit_logger import append_audit_event
    from farna.db.crud.guardrail_config import get_guardrail_pin
    from farna.db.crud.pipeline import get_pipeline_for_update
    from farna.db.crud.row_lock import set_mutation_row_lock_timeout

    evaluated_at = _aware_utc(now)
    # Bound the row-lock wait for the rest of THIS transaction BEFORE the first
    # lock: a contended pipeline row then raises SQLSTATE 55P03 so the sweep and
    # the post-finalisation call degrade instead of parking a pooled connection
    # indefinitely. The helper is a no-op on SQLite, the dialect the unit
    # fixtures use.
    await set_mutation_row_lock_timeout(session)
    # Serialise per pipeline: the row lock is held until the caller commits,
    # so a concurrent evaluation waits here, then re-reads the earned level and
    # the latest demotion's covered incident set under the lock and skips
    # already-covered incidents rather than double-applying a demotion.
    pipeline = await get_pipeline_for_update(session, pipeline_id, organisation_id=org_id)
    if pipeline is None:
        return None

    pin = GuardrailPin.from_json(org_id, await get_guardrail_pin(session, org_id))
    policy = pin_autonomy_policy(pin)
    window_end = evaluated_at
    window_start = window_end - timedelta(days=policy.rolling_window_days)
    dialect = (await session.connection()).dialect.name
    counts = await _gather_signal_counts(
        session,
        org_id=org_id,
        pipeline_id=pipeline_id,
        policy=policy,
        window_start=window_start,
        window_end=window_end,
        dialect=dialect,
    )
    signals, decision, triggering = evaluate_signal_rules(counts, policy)
    current_enum, ceiling_enum = _pipeline_levels(pipeline)
    report = PipelineSignalReport(
        pipeline_id=pipeline_id,
        window_start=window_start,
        window_end=window_end,
        policy=policy,
        policy_hash=hash_autonomy_policy(policy),
        signals=signals,
        decision=decision,
        triggering_signals=triggering,
        current_level=current_enum.value,
        proposed_level=_proposed_level(decision, current_enum, ceiling_enum),
        ceiling=ceiling_enum.value,
        mode=MODE_ENFORCED if gating_enabled else MODE_SHADOW,
        pipeline_name=getattr(pipeline, "name", None),
        owner_team_id=getattr(pipeline, "owner_team_id", None),
        reliability_owner_id=getattr(pipeline, "reliability_owner_id", None),
        incident_identities=dict(counts.incident_identities),
    )

    if gating_enabled and decision == DECISION_DEMOTION:
        return await _apply_enforced_demotion(
            session,
            report,
            org_id=org_id,
            pipeline_id=pipeline_id,
            dialect=dialect,
            evaluated_at=evaluated_at,
        )

    event_type = report.event_type
    if event_type is not None:
        await append_audit_event(
            session,
            org_id=org_id,
            event_type=event_type,
            actor_user_id=None,
            resource_type=_RESOURCE_PIPELINE,
            resource_id=pipeline_id,
            payload_json=_event_payload(report, event_type),
            request_id=None,
        )
    return report


async def _shadow_evaluation_enabled(session: Any, org_id: uuid.UUID) -> bool:
    """Resolve ``autonomy_gating`` for *org_id* using the caller's session.

    Reads the org ``feature_overrides`` from the same session (never opens a
    second connection for the org layer) and resolves through the canonical
    registry (``get_registry()``) so the durable per-install kill switch
    (``feature_flag_catalog.is_active``), system test overrides, hard-disable
    and org-overridable layers all compose exactly as every other flag reader
    does. An operator instance-kill therefore suppresses autonomy evaluation and
    demotion even when an organisation override enables the flag.
    """
    from farna.core.feature_flags import feature_overrides_from_settings, get_registry
    from farna.db.models.organisation import Organisation

    org = await session.get(Organisation, org_id)
    settings_json = org.settings_json if org is not None else None
    org_override = feature_overrides_from_settings(settings_json).get(AUTONOMY_GATING_FLAG)
    registry = get_registry()
    resolution = await registry.resolve_flag_resolution_with_org_override(AUTONOMY_GATING_FLAG, org_override)
    return bool(resolution.active)


def _demotion_notification_payload(report: PipelineSignalReport) -> dict[str, Any]:
    """Payload for the ``autonomy_demoted`` owner notification.

    Every template placeholder is always present so the mapper never renders
    ``[unknown]``. ``reliability_owner_id`` is the targeted in-app recipient
    when set (an eligible reliability owner need not belong to
    ``owner_team_id`` for an org-visible pipeline); ``owner_team_id`` routes
    webhook endpoints, and when no reliability owner is assigned the in-app
    notification falls back to org scope.
    """
    triggering = list(report.triggering_signals)
    return {
        "pipeline_id": str(report.pipeline_id),
        "pipeline_name": report.pipeline_name or str(report.pipeline_id),
        "previous_level": report.current_level,
        "new_level": report.proposed_level,
        "triggering_signals": triggering,
        "triggering_signals_label": ", ".join(triggering) or "evidence policy",
        "policy_hash": report.policy_hash,
        "policy_hash_short": report.policy_hash[:12],
        "sample_size": report.primary_sample_size(),
        "window_days": report.policy.rolling_window_days,
        "cooldown_days": report.policy.cooldown_days,
        "demoted_at": report.window_end.isoformat(),
        "evidence_fingerprint": _evidence_fingerprint(report),
        "owner_team_id": str(report.owner_team_id) if report.owner_team_id is not None else None,
        "reliability_owner_id": str(report.reliability_owner_id) if report.reliability_owner_id is not None else None,
    }


async def _notify_autonomy_demoted(
    report: PipelineSignalReport,
    *,
    org_id: uuid.UUID,
    notifier: Any = None,
) -> bool:
    """Dispatch the owner notification for an enforced demotion (post-commit).

    Bounded and failure-isolated: a slow/failed notification is logged and
    never rolls back the already-committed demotion. Webhooks route to the
    owner team's endpoints first with org-wide fallback (``team_id=None``
    when the pipeline has no owner team). The in-app notification targets the
    pipeline's ``reliability_owner_id`` (user-scoped) when assigned; otherwise
    it falls back to org scope.
    """
    try:
        if notifier is None:
            from farna.core.alert_dispatch import build_notifier
            from farna.settings import get_settings

            notifier = build_notifier(get_settings())
        from farna.core.notifier import EVENT_AUTONOMY_DEMOTED
    except asyncio.CancelledError:
        raise
    except Exception:
        _log.exception(
            "autonomy_signals.notification_init_failed",
            extra={"org_id": str(org_id), "pipeline_id": str(report.pipeline_id)},
        )
        return False
    try:
        await asyncio.wait_for(
            notifier.dispatch_event(
                org_id,
                EVENT_AUTONOMY_DEMOTED,
                _demotion_notification_payload(report),
                team_id=report.owner_team_id,
                target_user_id=report.reliability_owner_id,
            ),
            timeout=_NOTIFY_TIMEOUT_SECONDS,
        )
        return True
    except asyncio.CancelledError:
        raise
    except TimeoutError:
        _log.warning(
            "autonomy_signals.notification_timeout",
            extra={"event_type": EVENT_AUTONOMY_DEMOTED, "org_id": str(org_id), "pipeline_id": str(report.pipeline_id)},
        )
        return False
    except Exception:
        _log.exception(
            "autonomy_signals.notification_failed",
            extra={"event_type": EVENT_AUTONOMY_DEMOTED, "org_id": str(org_id), "pipeline_id": str(report.pipeline_id)},
        )
        return False


async def run_autonomy_shadow_evaluation(
    session_factory: Callable[[], Any] | None,
    *,
    org_id: uuid.UUID | None,
    pipeline_id: uuid.UUID | None,
    now: datetime | None = None,
    notifier: Any = None,
) -> PipelineSignalReport | None:
    """Flag-gated entry point for one pipeline (ADR 062 S3).

    With ``autonomy_gating`` active the evaluation ENFORCES automatic demotion
    (one step down, ``pipeline.autonomy_demoted``, owner notification) while a
    promotion decision stays a shadow proposal. With the flag OFF nothing is
    evaluated: no state change, no event, no notification. The DB write + audit
    commit inside one transaction; the notification is dispatched AFTER commit,
    bounded and failure-isolated. Fail-open: returns None on a missing
    dependency, flag-off, missing pipeline or any evaluation failure (logged).
    """
    if session_factory is None or org_id is None or pipeline_id is None:
        return None
    try:
        from farna.db.background import apply_background_grant

        async with session_factory() as session, session.begin():
            await apply_background_grant(session, org_id)
            if not await _shadow_evaluation_enabled(session, org_id):
                return None
            report = await evaluate_pipeline_in_session(
                session,
                org_id=org_id,
                pipeline_id=pipeline_id,
                now=now,
                gating_enabled=True,
            )
    except asyncio.CancelledError:
        raise
    except Exception:
        _log.exception(
            "autonomy_signals.evaluation_failed",
            extra={"org_id": str(org_id), "pipeline_id": str(pipeline_id)},
        )
        return None
    if report is not None and report.demotion_applied:
        await _notify_autonomy_demoted(report, org_id=org_id, notifier=notifier)
    return report


# ---------------------------------------------------------------------------
# Periodic sweep
# ---------------------------------------------------------------------------

ShadowEvaluator = Callable[..., Awaitable[PipelineSignalReport | None]]


async def _list_active_pipelines(session: Any) -> list[tuple[uuid.UUID, uuid.UUID]]:
    from farna.db.models.organisation import Organisation

    rows = (
        await session.execute(
            sa.select(Pipeline.id, Pipeline.organisation_id)
            .join(Organisation, Organisation.id == Pipeline.organisation_id)
            .where(
                Organisation.status == "active",
                Pipeline.deleted_at.is_(None),
            )
        )
    ).all()
    return [(row[0], row[1]) for row in rows]


def _sweep_outcome_key(report: PipelineSignalReport | None) -> str:
    if report is None:
        return "skipped"
    if report.decision == DECISION_DEMOTION:
        if getattr(report, "demotion_applied", False):
            return "demoted"
        if getattr(report, "mode", MODE_SHADOW) == MODE_ENFORCED:
            return "demotion_skipped"
        return "demotion_shadowed"
    if report.decision == DECISION_PROMOTION:
        return "promotion_shadowed"
    if report.decision == DECISION_INSUFFICIENT:
        return "insufficient_evidence"
    return "no_action"


async def sweep_autonomy_shadow_evaluations(
    session_factory: Callable[[], Any],
    *,
    evaluator: ShadowEvaluator = run_autonomy_shadow_evaluation,
    now: datetime | None = None,
    notifier: Any = None,
) -> dict[str, int]:
    """Periodic evaluation across every active org's pipelines.

    Under ``autonomy_gating`` a tripped demotion is enforced and counted as
    ``demoted``; a demotion skipped for incidents already covered by the prior
    demotion (or at the floor) counts as ``demotion_skipped``. One pipeline's
    failure never aborts the sweep (per-pipeline isolation).
    """
    stats = {
        "pipelines": 0,
        "demoted": 0,
        "demotion_skipped": 0,
        "demotion_shadowed": 0,
        "promotion_shadowed": 0,
        "insufficient_evidence": 0,
        "no_action": 0,
        "skipped": 0,
        "errors": 0,
    }
    async with session_factory() as session, session.begin():
        targets = await _list_active_pipelines(session)
    stats["pipelines"] = len(targets)
    for pipeline_id, org_id in targets:
        try:
            if notifier is None:
                report = await evaluator(session_factory, org_id=org_id, pipeline_id=pipeline_id, now=now)
            else:
                report = await evaluator(session_factory, org_id=org_id, pipeline_id=pipeline_id, now=now, notifier=notifier)
        except asyncio.CancelledError:
            raise
        except Exception:
            stats["errors"] += 1
            _log.exception(
                "autonomy_signals.sweep_pipeline_failed",
                extra={"org_id": str(org_id), "pipeline_id": str(pipeline_id)},
            )
            continue
        stats[_sweep_outcome_key(report)] += 1
    return stats


__all__ = [
    "AUTONOMY_DEMOTED",
    "AUTONOMY_DEMOTION_SHADOWED",
    "AUTONOMY_PROMOTION_SHADOWED",
    "DECISION_DEMOTION",
    "DECISION_INSUFFICIENT",
    "DECISION_NO_ACTION",
    "DECISION_PROMOTION",
    "DEMOTION_SIGNALS",
    "MODE_ENFORCED",
    "MODE_SHADOW",
    "SIGNAL_ESCAPES",
    "SIGNAL_EVASION_DRIFT",
    "SIGNAL_HUMAN_REJECTION",
    "SIGNAL_PERSISTENT_VIOLATIONS",
    "PipelineSignalReport",
    "ShadowEvaluator",
    "SignalCounts",
    "SignalEvaluation",
    "evaluate_pipeline_in_session",
    "evaluate_signal_rules",
    "run_autonomy_shadow_evaluation",
    "sweep_autonomy_shadow_evaluations",
]
