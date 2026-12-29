"""Evidence-driven autonomy signal evaluator — shadow mode (ADR 062 S2).

Computes the four autonomy-gating signals per pipeline over a rolling window
and, in **shadow mode only**, appends an evidence snapshot to the audit chain:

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

Shadow mode (ADR 062 §6): behind the default-OFF ``autonomy_gating`` flag the
evaluator emits ``pipeline.autonomy_demotion_shadowed`` /
``pipeline.autonomy_promotion_shadowed`` with the evidence snapshot (signal
values, window, sample size, policy hash) and changes NO autonomy state.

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
import logging
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import sqlalchemy as sa

from farna.core.analytics.guardrails import (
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

# Shadow-mode audit event types (ADR 062 §6-§7).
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

_BYPASS_OUTCOMES = (GATE_OUTCOME_SKIPPED, GATE_OUTCOME_AUTO_APPROVED)
_AI_CORRECTION_HANDLER_TYPES = ("ai_correction", "ai_correction_with_human_review")
_EVENT_CORRECTION_ESCALATED = "guardrail.correction_escalated"
_VERDICT_BUDGET_EXHAUSTED = "budget_exhausted"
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
    by construction.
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


@dataclass(frozen=True)
class PipelineSignalReport:
    """The evaluated signals plus the shadow decision for one pipeline."""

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

    @property
    def event_type(self) -> str | None:
        """The shadow audit event for this decision, or None when no event."""
        if self.decision == DECISION_DEMOTION:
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
        """The evidence snapshot recorded on a shadow event."""
        return {
            "pipeline_id": str(self.pipeline_id),
            "mode": MODE_SHADOW,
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


def _build_budget_exhausted_stmt(
    dialect: str,
    org_id: uuid.UUID,
    pipeline_id: uuid.UUID,
    window_start: datetime,
    window_end: datetime,
) -> sa.Select[*tuple[Any, ...]]:
    return (
        sa.select(sa.func.count().label("budget_exhausted"))
        .select_from(AuditEvent)
        .join(FeedbackRecord, FeedbackRecord.id == AuditEvent.resource_id)
        .join(Run, Run.id == FeedbackRecord.run_id)
        .where(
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

    current_evasion = (await session.execute(_build_evasion_window_stmt(dialect, org_id, pipeline_id, window_start, window_end))).one()
    baseline_days = max(min(policy.rolling_window_days, policy.baseline_window_days), 1)
    baseline_start = window_start - timedelta(days=baseline_days)
    baseline_evasion = (await session.execute(_build_evasion_window_stmt(dialect, org_id, pipeline_id, baseline_start, window_start))).one()

    bypassed = _build_bypassed_runs_subquery(dialect, org_id, pipeline_id, window_start, window_end)
    bypassed_runs = _int_scalar(await session.execute(sa.select(sa.func.count()).select_from(bypassed)))
    feedback_ids, correction_ids, policy_block_ids, blocked_run_ids = _build_escape_selects(org_id, bypassed)
    escape_feedback = _int_scalar(await session.execute(sa.select(sa.func.count()).select_from(feedback_ids.subquery())))
    escape_correction = _int_scalar(await session.execute(sa.select(sa.func.count()).select_from(correction_ids.subquery())))
    escape_policy_block = _int_scalar(await session.execute(sa.select(sa.func.count()).select_from(policy_block_ids.subquery())))
    escape_blocked_runs = _int_scalar(await session.execute(sa.select(sa.func.count()).select_from(blocked_run_ids.subquery())))
    escape_union = sa.union(feedback_ids, correction_ids, policy_block_ids, blocked_run_ids)
    escape_runs = _int_scalar(await session.execute(sa.select(sa.func.count()).select_from(escape_union.subquery())))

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
        escape_feedback=escape_feedback,
        escape_correction=escape_correction,
        escape_blocked=escape_policy_block + escape_blocked_runs,
        fired_gate_decisions=int(fired_row.decided_total or 0),
        fired_gate_rejections=int(fired_row.rejected_total or 0),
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


def _event_payload(report: PipelineSignalReport, event_type: str) -> dict[str, Any]:
    from farna.core.audit_logger.labels import SYSTEM_ACTOR, short_id

    snapshot = report.evidence_snapshot()
    direction = "demotion" if event_type == AUTONOMY_DEMOTION_SHADOWED else "promotion"
    snapshot["actor"] = SYSTEM_ACTOR
    snapshot["summary"] = f"Autonomy {direction} shadowed for pipeline {short_id(report.pipeline_id) or 'unknown'} ({', '.join(report.triggering_signals) or 'no trigger'}; policy {report.policy_hash[:12]})"
    return snapshot


async def evaluate_pipeline_in_session(
    session: Any,
    *,
    org_id: uuid.UUID,
    pipeline_id: uuid.UUID,
    now: datetime | None = None,
) -> PipelineSignalReport | None:
    """Evaluate one pipeline inside *session* and append the shadow event."""
    from farna.core.audit_logger import append_audit_event
    from farna.db.crud.guardrail_config import get_guardrail_pin
    from farna.db.crud.pipeline import get_pipeline

    evaluated_at = _aware_utc(now)
    pipeline = await get_pipeline(session, pipeline_id, organisation_id=org_id)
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
    does. An operator instance-kill therefore suppresses shadow evaluation even
    when an organisation override enables the flag.
    """
    from farna.core.feature_flags import feature_overrides_from_settings, get_registry
    from farna.db.models.organisation import Organisation

    org = await session.get(Organisation, org_id)
    settings_json = org.settings_json if org is not None else None
    org_override = feature_overrides_from_settings(settings_json).get(AUTONOMY_GATING_FLAG)
    registry = get_registry()
    resolution = await registry.resolve_flag_resolution_with_org_override(AUTONOMY_GATING_FLAG, org_override)
    return bool(resolution.active)


async def run_autonomy_shadow_evaluation(
    session_factory: Callable[[], Any] | None,
    *,
    org_id: uuid.UUID | None,
    pipeline_id: uuid.UUID | None,
    now: datetime | None = None,
) -> PipelineSignalReport | None:
    """Shadow-mode entry point for one pipeline (gated on ``autonomy_gating``).

    Fail-open: returns None on a missing dependency, flag-off, missing pipeline
    or any failure (logged). NEVER changes autonomy state.
    """
    if session_factory is None or org_id is None or pipeline_id is None:
        return None
    try:
        from farna.db.rls import set_rls_execution_context, set_rls_org

        async with session_factory() as session, session.begin():
            await set_rls_org(session, org_id)
            await set_rls_execution_context(session)
            if not await _shadow_evaluation_enabled(session, org_id):
                return None
            return await evaluate_pipeline_in_session(session, org_id=org_id, pipeline_id=pipeline_id, now=now)
    except asyncio.CancelledError:
        raise
    except Exception:
        _log.exception(
            "autonomy_signals.shadow_evaluation_failed",
            extra={"org_id": str(org_id), "pipeline_id": str(pipeline_id)},
        )
        return None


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


async def sweep_autonomy_shadow_evaluations(
    session_factory: Callable[[], Any],
    *,
    evaluator: ShadowEvaluator = run_autonomy_shadow_evaluation,
    now: datetime | None = None,
) -> dict[str, int]:
    """Periodic shadow evaluation across every active org's pipelines.

    One pipeline's failure never aborts the sweep (per-pipeline isolation).
    """
    stats = {
        "pipelines": 0,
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
            report = await evaluator(session_factory, org_id=org_id, pipeline_id=pipeline_id, now=now)
        except asyncio.CancelledError:
            raise
        except Exception:
            stats["errors"] += 1
            _log.exception(
                "autonomy_signals.sweep_pipeline_failed",
                extra={"org_id": str(org_id), "pipeline_id": str(pipeline_id)},
            )
            continue
        if report is None:
            stats["skipped"] += 1
            continue
        if report.decision == DECISION_DEMOTION:
            stats["demotion_shadowed"] += 1
        elif report.decision == DECISION_PROMOTION:
            stats["promotion_shadowed"] += 1
        elif report.decision == DECISION_INSUFFICIENT:
            stats["insufficient_evidence"] += 1
        else:
            stats["no_action"] += 1
    return stats


__all__ = [
    "AUTONOMY_DEMOTION_SHADOWED",
    "AUTONOMY_PROMOTION_SHADOWED",
    "DECISION_DEMOTION",
    "DECISION_INSUFFICIENT",
    "DECISION_NO_ACTION",
    "DECISION_PROMOTION",
    "DEMOTION_SIGNALS",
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
