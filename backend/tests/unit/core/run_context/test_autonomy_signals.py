"""Unit tests for the FAR-1176 shadow autonomy signal evaluator.

Covers:

* the four signal rules (persistent guardrail violations, evasion drift,
  escape rate on bypassed gates, human rejection rate on fired gates) —
  including the below-minimum-sample no-op and proof that no raw pass rate is
  ever an input;
* the shadow decision mapping, evidence snapshot and proposed-level derivation;
* the SQL statement builders (predicates + dialect-aware JSON extraction);
* per-pipeline evaluation + shadow-event emission against a real in-memory
  SQLite schema (the full escape join across failure FeedbackRecord, correction
  run and downstream check/eval block);
* the ``autonomy_gating`` flag gate and fail-open behaviour;
* the periodic sweep (per-pipeline isolation, decision counting).
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncGenerator
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import Table, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

from farna.core.guardrails.config import (
    AutonomyPolicy,
    AutonomyPolicyThresholds,
    AutonomySampleMinimums,
    GuardrailPin,
    hash_autonomy_policy,
    hash_config_set,
    load_config_set,
)
from farna.core.run_context import autonomy_signals as sig
from farna.db.models.account import Account
from farna.db.models.audit_event import AuditChainHead, AuditEvent
from farna.db.models.base import Base
from farna.db.models.feedback_record import FeedbackRecord
from farna.db.models.hitl_claim import HitlClaim
from farna.db.models.organisation import Organisation
from farna.db.models.pipeline import Pipeline
from farna.db.models.policy_gate_decision import PolicyGateDecision
from farna.db.models.run import Run

_ORG = uuid.UUID("00000000-0000-0000-0000-000000000001")
_ACCOUNT = uuid.UUID("00000000-0000-0000-0000-000000000002")
_PIPELINE = uuid.UUID("00000000-0000-0000-0000-000000000003")

_TABLES: list[Table] = cast(
    list[Table],
    [
        Organisation.__table__,
        Account.__table__,
        Pipeline.__table__,
        Run.__table__,
        FeedbackRecord.__table__,
        HitlClaim.__table__,
        PolicyGateDecision.__table__,
        AuditEvent.__table__,
        AuditChainHead.__table__,
    ],
)

_POLICY_YAML = """
version: 1
guardrails: []
autonomy_policy:
  rolling_window_days: 7
  baseline_window_days: 7
  thresholds:
    persistent_violation_rate: 0.5
    evasion_drift_margin: 0.05
    escape_rate: 0.5
    human_rejection_rate: 0.5
  sample_minimums:
    persistent_violation_corrections: 1
    evasion_guarded_runs: 1
    escape_bypassed_runs: 1
    fired_gate_decisions: 1
  cooldown_days: 3
  hysteresis_clean_gates: 2
"""


def _policy(**overrides: Any) -> AutonomyPolicy:
    thresholds = AutonomyPolicyThresholds(
        persistent_violation_rate=overrides.get("persistent_violation_rate", 0.25),
        evasion_drift_margin=overrides.get("evasion_drift_margin", 0.05),
        escape_rate=overrides.get("escape_rate", 0.5),
        human_rejection_rate=overrides.get("human_rejection_rate", 0.5),
    )
    minimums = AutonomySampleMinimums(
        persistent_violation_corrections=overrides.get("persistent_min", 4),
        evasion_guarded_runs=overrides.get("evasion_min", 4),
        escape_bypassed_runs=overrides.get("escape_min", 4),
        fired_gate_decisions=overrides.get("fired_min", 4),
    )
    return AutonomyPolicy(
        rolling_window_days=overrides.get("window", 30),
        baseline_window_days=overrides.get("baseline", 30),
        thresholds=thresholds,
        sample_minimums=minimums,
        cooldown_days=overrides.get("cooldown", 14),
        hysteresis_clean_gates=overrides.get("hysteresis", 10),
    )


def _rules(counts: sig.SignalCounts, policy: AutonomyPolicy | None = None) -> dict[str, sig.SignalEvaluation]:
    signals, _decision, _triggering = sig.evaluate_signal_rules(counts, policy or _policy())
    return signals


# ---------------------------------------------------------------------------
# Pure rules
# ---------------------------------------------------------------------------


class TestPersistentViolationRule:
    def test_below_minimum_sample_is_noop(self) -> None:
        # 3 corrections, all budget-exhausted (100%) but minimum is 4.
        signals = _rules(sig.SignalCounts(corrections_total=3, budget_exhausted=3))
        result = signals[sig.SIGNAL_PERSISTENT_VIOLATIONS]
        assert result.sufficient_evidence is False
        assert result.rule_fired is False
        assert result.sample_size == 3
        assert result.minimum_sample_size == 4

    def test_at_threshold_trips(self) -> None:
        signals = _rules(sig.SignalCounts(corrections_total=8, budget_exhausted=2))
        result = signals[sig.SIGNAL_PERSISTENT_VIOLATIONS]
        assert result.sufficient_evidence is True
        assert result.value == 0.25
        assert result.rule_fired is True
        assert result.details["budget_exhausted"] == 2
        assert result.details["corrections_total"] == 8

    def test_below_threshold_does_not_trip(self) -> None:
        signals = _rules(sig.SignalCounts(corrections_total=8, budget_exhausted=1))
        result = signals[sig.SIGNAL_PERSISTENT_VIOLATIONS]
        assert result.sufficient_evidence is True
        assert result.value == 0.125
        assert result.rule_fired is False


class TestEvasionDriftRule:
    def test_unexpected_skip_trips(self) -> None:
        counts = sig.SignalCounts(
            evasion_guarded_runs=5,
            evasion_bound=20,
            evasion_errored=0,
            evasion_unexpected_skips=1,
            baseline_bound=20,
            baseline_errored=0,
        )
        result = _rules(counts)[sig.SIGNAL_EVASION_DRIFT]
        assert result.sufficient_evidence is True
        assert result.rule_fired is True
        assert result.details["drift_indicator"] == "drift"
        assert result.details["unexpected_skips"] == 1

    def test_errored_rate_beyond_margin_trips(self) -> None:
        counts = sig.SignalCounts(
            evasion_guarded_runs=5,
            evasion_bound=100,
            evasion_errored=10,
            baseline_bound=100,
            baseline_errored=2,
        )
        result = _rules(counts)[sig.SIGNAL_EVASION_DRIFT]
        assert result.sufficient_evidence is True
        assert result.rule_fired is True
        assert result.value == pytest.approx(0.1)
        assert result.details["baseline_errored_rate"] == pytest.approx(0.02)

    def test_in_band_does_not_trip(self) -> None:
        counts = sig.SignalCounts(
            evasion_guarded_runs=5,
            evasion_bound=100,
            evasion_errored=4,
            baseline_bound=100,
            baseline_errored=3,
        )
        result = _rules(counts)[sig.SIGNAL_EVASION_DRIFT]
        assert result.rule_fired is False
        assert result.details["drift_indicator"] == "in_band"

    def test_no_baseline_does_not_trip(self) -> None:
        counts = sig.SignalCounts(
            evasion_guarded_runs=5,
            evasion_bound=10,
            evasion_errored=2,
            baseline_bound=0,
            baseline_errored=0,
        )
        result = _rules(counts)[sig.SIGNAL_EVASION_DRIFT]
        assert result.rule_fired is False
        assert result.details["drift_indicator"] == "no_baseline"

    def test_below_minimum_sample_is_noop_even_when_drifting(self) -> None:
        counts = sig.SignalCounts(
            evasion_guarded_runs=2,
            evasion_bound=10,
            evasion_errored=10,
            evasion_unexpected_skips=5,
        )
        result = _rules(counts)[sig.SIGNAL_EVASION_DRIFT]
        assert result.sufficient_evidence is False
        assert result.rule_fired is False

    def test_policy_margin_controls_drift(self) -> None:
        counts = sig.SignalCounts(
            evasion_guarded_runs=5,
            evasion_bound=100,
            evasion_errored=10,
            baseline_bound=100,
            baseline_errored=2,
        )
        # +8pp exceeds a 0.05 margin but not a 0.10 margin.
        default_margin = _rules(counts, _policy(evasion_drift_margin=0.05))[sig.SIGNAL_EVASION_DRIFT]
        wide_margin = _rules(counts, _policy(evasion_drift_margin=0.10))[sig.SIGNAL_EVASION_DRIFT]
        assert default_margin.rule_fired is True
        assert wide_margin.rule_fired is False


class TestEscapeRule:
    def test_at_threshold_trips_with_details(self) -> None:
        counts = sig.SignalCounts(
            bypassed_runs=4,
            escape_runs=2,
            escape_feedback=2,
            escape_correction=1,
            escape_blocked=1,
        )
        result = _rules(counts)[sig.SIGNAL_ESCAPES]
        assert result.sufficient_evidence is True
        assert result.value == 0.5
        assert result.rule_fired is True
        assert result.details["escape_feedback"] == 2
        assert result.details["escape_correction_run"] == 1
        assert result.details["escape_downstream_block"] == 1

    def test_below_threshold_does_not_trip(self) -> None:
        result = _rules(sig.SignalCounts(bypassed_runs=4, escape_runs=1))[sig.SIGNAL_ESCAPES]
        assert result.sufficient_evidence is True
        assert result.rule_fired is False

    def test_below_minimum_sample_is_noop(self) -> None:
        result = _rules(sig.SignalCounts(bypassed_runs=1, escape_runs=1))[sig.SIGNAL_ESCAPES]
        assert result.sufficient_evidence is False
        assert result.rule_fired is False


class TestHumanRejectionRule:
    def test_low_rejection_is_promotion_eligible(self) -> None:
        result = _rules(sig.SignalCounts(fired_gate_decisions=10, fired_gate_rejections=2))[sig.SIGNAL_HUMAN_REJECTION]
        assert result.sufficient_evidence is True
        assert result.value == pytest.approx(0.2)
        assert result.rule_fired is True
        assert result.details["rejections"] == 2
        assert result.details["decided_fired_gates"] == 10

    def test_at_threshold_is_eligible(self) -> None:
        result = _rules(sig.SignalCounts(fired_gate_decisions=4, fired_gate_rejections=2))[sig.SIGNAL_HUMAN_REJECTION]
        assert result.rule_fired is True

    def test_high_rejection_is_not_eligible(self) -> None:
        result = _rules(sig.SignalCounts(fired_gate_decisions=5, fired_gate_rejections=4))[sig.SIGNAL_HUMAN_REJECTION]
        assert result.sufficient_evidence is True
        assert result.rule_fired is False

    def test_below_minimum_sample_is_noop(self) -> None:
        result = _rules(sig.SignalCounts(fired_gate_decisions=2, fired_gate_rejections=0))[sig.SIGNAL_HUMAN_REJECTION]
        assert result.sufficient_evidence is False
        assert result.rule_fired is False


class TestDecisionMapping:
    def test_demotion_takes_precedence_over_promotion(self) -> None:
        counts = sig.SignalCounts(
            corrections_total=8,
            budget_exhausted=8,
            bypassed_runs=4,
            escape_runs=4,
            fired_gate_decisions=10,
            fired_gate_rejections=0,
        )
        _signals, decision, triggering = sig.evaluate_signal_rules(counts, _policy(persistent_violation_rate=0.5, escape_rate=0.5))
        assert decision == sig.DECISION_DEMOTION
        assert sig.SIGNAL_PERSISTENT_VIOLATIONS in triggering
        assert sig.SIGNAL_ESCAPES in triggering
        assert sig.SIGNAL_HUMAN_REJECTION not in triggering

    def test_promotion_when_only_promotion_eligible(self) -> None:
        counts = sig.SignalCounts(fired_gate_decisions=10, fired_gate_rejections=0)
        _signals, decision, triggering = sig.evaluate_signal_rules(counts, _policy())
        assert decision == sig.DECISION_PROMOTION
        assert triggering == [sig.SIGNAL_HUMAN_REJECTION]

    def test_insufficient_when_no_signal_has_evidence(self) -> None:
        _signals, decision, triggering = sig.evaluate_signal_rules(sig.SignalCounts(), _policy())
        assert decision == sig.DECISION_INSUFFICIENT
        assert not triggering

    def test_no_action_when_evidence_exists_but_no_rule_fired(self) -> None:
        counts = sig.SignalCounts(corrections_total=8, budget_exhausted=0)
        _signals, decision, triggering = sig.evaluate_signal_rules(counts, _policy())
        assert decision == sig.DECISION_NO_ACTION
        assert not triggering

    def test_no_action_when_promotion_evidence_shows_high_rejection(self) -> None:
        counts = sig.SignalCounts(fired_gate_decisions=10, fired_gate_rejections=9)
        _signals, decision, triggering = sig.evaluate_signal_rules(counts, _policy())
        assert decision == sig.DECISION_NO_ACTION
        assert not triggering


class TestNoRawPassRate:
    def test_signal_inputs_and_outputs_carry_no_raw_pass_rate(self) -> None:
        counts = sig.SignalCounts()
        assert not hasattr(counts, "raw_pass_rate")
        assert not hasattr(counts, "pass_rate")
        signals, _decision, _triggering = sig.evaluate_signal_rules(counts, _policy())
        assert set(signals) == {
            sig.SIGNAL_PERSISTENT_VIOLATIONS,
            sig.SIGNAL_EVASION_DRIFT,
            sig.SIGNAL_ESCAPES,
            sig.SIGNAL_HUMAN_REJECTION,
        }
        for name, evaluation in signals.items():
            assert "pass_rate" not in name
            assert "raw" not in name
            assert "pass_rate" not in evaluation.details
            assert "raw_pass_rate" not in evaluation.details

    def test_many_clean_corrections_cannot_trip_a_demotion_on_their_own(self) -> None:
        # 100 corrections, none budget-exhausted -> a high "pass rate" but no
        # persistent violation: the rule must not fire.
        counts = sig.SignalCounts(corrections_total=100, budget_exhausted=0)
        _signals, decision, _triggering = sig.evaluate_signal_rules(counts, _policy())
        assert decision == sig.DECISION_NO_ACTION


# ---------------------------------------------------------------------------
# Report / evidence snapshot / level derivation
# ---------------------------------------------------------------------------


def _report(
    decision: str,
    signals: dict[str, sig.SignalEvaluation],
    triggering: list[str],
    policy: AutonomyPolicy | None = None,
    incident_identities: dict[str, tuple[str, ...]] | None = None,
    mode: str = sig.MODE_SHADOW,
    demotion_applied: bool = False,
) -> sig.PipelineSignalReport:
    chosen = policy or _policy()
    window_end = datetime(2026, 12, 1, tzinfo=UTC)
    return sig.PipelineSignalReport(
        pipeline_id=_PIPELINE,
        window_start=window_end - timedelta(days=chosen.rolling_window_days),
        window_end=window_end,
        policy=chosen,
        policy_hash=hash_autonomy_policy(chosen),
        signals=signals,
        decision=decision,
        triggering_signals=triggering,
        current_level="notify_on_complete",
        proposed_level="manual_approval",
        ceiling="fully_autonomous",
        mode=mode,
        demotion_applied=demotion_applied,
        incident_identities=incident_identities or {},
    )


class TestReportAndEvidence:
    def test_evidence_snapshot_fields(self) -> None:
        signals, decision, triggering = sig.evaluate_signal_rules(sig.SignalCounts(corrections_total=8, budget_exhausted=8), _policy())
        report = _report(decision, signals, triggering)
        snapshot = report.evidence_snapshot()
        assert snapshot["pipeline_id"] == str(_PIPELINE)
        assert snapshot["decision"] == sig.DECISION_DEMOTION
        assert snapshot["triggering_signals"] == triggering
        assert snapshot["policy_hash"] == hash_autonomy_policy(report.policy)
        assert snapshot["window"]["days"] == report.policy.rolling_window_days
        assert snapshot["window"]["start"] == report.window_start.isoformat()
        assert snapshot["window"]["end"] == report.window_end.isoformat()
        assert snapshot["sample_size"] == 8
        assert snapshot["mode"] == sig.MODE_SHADOW
        assert snapshot["cooldown_days"] == report.policy.cooldown_days
        assert snapshot["hysteresis_clean_gates"] == report.policy.hysteresis_clean_gates
        assert set(snapshot["signals"]) == set(signals)
        assert snapshot["signals"][sig.SIGNAL_PERSISTENT_VIOLATIONS]["value"] == 1.0

    def test_primary_sample_size_falls_back_to_max(self) -> None:
        signals, _decision, _triggering = sig.evaluate_signal_rules(sig.SignalCounts(corrections_total=8), _policy())
        report = _report(sig.DECISION_INSUFFICIENT, signals, [])
        assert report.primary_sample_size() == 8

    def test_notification_payload_falls_back_when_optional_ids_are_missing(self) -> None:
        signals, decision, triggering = sig.evaluate_signal_rules(sig.SignalCounts(corrections_total=8, budget_exhausted=8), _policy())
        report = _report(decision, signals, triggering)
        payload = sig._demotion_notification_payload(report)
        assert payload["pipeline_name"] == str(_PIPELINE)
        assert payload["owner_team_id"] is None
        assert payload["reliability_owner_id"] is None
        assert payload["triggering_signals_label"] == sig.SIGNAL_PERSISTENT_VIOLATIONS

    def test_event_type_mapping(self) -> None:
        signals, decision, triggering = sig.evaluate_signal_rules(sig.SignalCounts(corrections_total=8, budget_exhausted=8), _policy())
        demotion = _report(decision, signals, triggering)
        assert demotion.event_type == sig.AUTONOMY_DEMOTION_SHADOWED

        promo_signals, promo_decision, promo_triggering = sig.evaluate_signal_rules(sig.SignalCounts(fired_gate_decisions=10), _policy())
        promotion = _report(promo_decision, promo_signals, promo_triggering)
        assert promotion.event_type == sig.AUTONOMY_PROMOTION_SHADOWED

        no_action = _report(sig.DECISION_INSUFFICIENT, signals, [])
        assert no_action.event_type is None

        enforced_applied = _report(decision, signals, triggering, mode=sig.MODE_ENFORCED, demotion_applied=True)
        assert enforced_applied.event_type == sig.AUTONOMY_DEMOTED
        enforced_skipped = _report(decision, signals, triggering, mode=sig.MODE_ENFORCED, demotion_applied=False)
        assert enforced_skipped.event_type is None

    def test_fingerprint_prefers_incident_identity_over_raw_counts(self) -> None:
        signals_a, decision_a, triggering_a = sig.evaluate_signal_rules(sig.SignalCounts(bypassed_runs=4, escape_runs=2), _policy())
        signals_b, decision_b, triggering_b = sig.evaluate_signal_rules(sig.SignalCounts(bypassed_runs=10, escape_runs=5), _policy())
        identities = {sig.SIGNAL_ESCAPES: ("run-1:feedback",)}
        report_a = _report(decision_a, signals_a, triggering_a, incident_identities=identities)
        report_b = _report(decision_b, signals_b, triggering_b, incident_identities=identities)
        assert sig._evidence_fingerprint(report_a) == sig._evidence_fingerprint(report_b)

    def test_fingerprint_falls_back_to_signal_evidence_without_incident_identity(self) -> None:
        signals_a, decision_a, triggering_a = sig.evaluate_signal_rules(sig.SignalCounts(bypassed_runs=4, escape_runs=2), _policy())
        signals_b, decision_b, triggering_b = sig.evaluate_signal_rules(sig.SignalCounts(bypassed_runs=10, escape_runs=5), _policy())
        report_a = _report(decision_a, signals_a, triggering_a)
        report_b = _report(decision_b, signals_b, triggering_b)
        assert sig._evidence_fingerprint(report_a) != sig._evidence_fingerprint(report_b)


class TestLevelDerivation:
    def test_pipeline_levels_default_and_ceiling(self) -> None:
        pipeline = SimpleNamespace(default_autonomy_level="notify_on_complete", earned_autonomy_level=None, max_autonomy_level="fully_autonomous")
        current, ceiling = sig._pipeline_levels(cast("Pipeline", pipeline))
        assert current.value == "notify_on_complete"
        assert ceiling.value == "fully_autonomous"

    def test_pipeline_levels_earned_is_clamped_to_ceiling(self) -> None:
        pipeline = SimpleNamespace(default_autonomy_level="manual_approval", earned_autonomy_level="fully_autonomous", max_autonomy_level="notify_on_complete")
        current, ceiling = sig._pipeline_levels(cast("Pipeline", pipeline))
        assert current.value == "notify_on_complete"
        assert ceiling.value == "notify_on_complete"

    def test_pipeline_levels_invalid_values_fall_back_safely(self) -> None:
        pipeline = SimpleNamespace(default_autonomy_level="bogus", earned_autonomy_level="also-bogus", max_autonomy_level="nope")
        current, ceiling = sig._pipeline_levels(cast("Pipeline", pipeline))
        assert current.value == "manual_approval"
        assert ceiling.value == "manual_approval"

    def test_pipeline_levels_ceiling_below_default_uses_default(self) -> None:
        pipeline = SimpleNamespace(default_autonomy_level="fully_autonomous", earned_autonomy_level=None, max_autonomy_level="manual_approval")
        _current, ceiling = sig._pipeline_levels(cast("Pipeline", pipeline))
        assert ceiling.value == "fully_autonomous"

    def test_proposed_level_demotes_one_step(self) -> None:
        proposed = sig._proposed_level(sig.DECISION_DEMOTION, sig.AutonomyLevel.FULLY_AUTONOMOUS, sig.AutonomyLevel.FULLY_AUTONOMOUS)
        assert proposed == "notify_on_complete"
        floor = sig._proposed_level(sig.DECISION_DEMOTION, sig.AutonomyLevel.MANUAL_APPROVAL, sig.AutonomyLevel.FULLY_AUTONOMOUS)
        assert floor == "manual_approval"

    def test_proposed_level_promotes_one_step_capped_at_ceiling(self) -> None:
        proposed = sig._proposed_level(sig.DECISION_PROMOTION, sig.AutonomyLevel.MANUAL_APPROVAL, sig.AutonomyLevel.NOTIFY_ON_COMPLETE)
        assert proposed == "notify_on_complete"
        capped = sig._proposed_level(sig.DECISION_PROMOTION, sig.AutonomyLevel.NOTIFY_ON_COMPLETE, sig.AutonomyLevel.NOTIFY_ON_COMPLETE)
        assert capped == "notify_on_complete"

    def test_proposed_level_none_for_non_shadow_decision(self) -> None:
        assert sig._proposed_level(sig.DECISION_NO_ACTION, sig.AutonomyLevel.MANUAL_APPROVAL, sig.AutonomyLevel.MANUAL_APPROVAL) is None

    def test_aware_utc_normalises_naive_and_keeps_aware(self) -> None:
        naive = datetime(2026, 1, 1, 12, 0)
        assert sig._aware_utc(naive).tzinfo == UTC
        aware = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
        assert sig._aware_utc(aware) is aware
        assert sig._aware_utc(None).tzinfo == UTC


# ---------------------------------------------------------------------------
# Statement builders
# ---------------------------------------------------------------------------


def _sql(stmt: Any) -> str:
    return str(stmt.compile(compile_kwargs={"literal_binds": True}))


class TestStatementBuilders:
    def _bounds(self) -> tuple[datetime, datetime]:
        return datetime(2026, 1, 1, tzinfo=UTC), datetime(2026, 2, 1, tzinfo=UTC)

    def test_corrections_total_stmt(self) -> None:
        start, end = self._bounds()
        sql = _sql(sig._build_corrections_total_stmt(_ORG, _PIPELINE, start, end))
        assert "feedback_records.organisation_id =" in sql
        assert "runs.organisation_id =" in sql
        assert "runs.pipeline_id =" in sql
        assert "'ai_correction'" in sql
        assert "'ai_correction_with_human_review'" in sql
        assert "feedback_records.created_at >=" in sql

    def test_budget_exhausted_stmt_postgres_and_sqlite(self) -> None:
        start, end = self._bounds()
        pg = _sql(sig._build_budget_exhausted_stmt("postgresql", _ORG, _PIPELINE, start, end))
        assert "guardrail.correction_escalated" in pg
        assert "payload_json ->> 'verdict'" in pg
        assert "audit_events.resource_type =" in pg
        assert "budget_exhausted" in pg
        sq = _sql(sig._build_budget_exhausted_stmt("sqlite", _ORG, _PIPELINE, start, end))
        assert "json_extract(audit_events.payload_json, '$.verdict')" in sq

    def test_evasion_window_stmt(self) -> None:
        start, end = self._bounds()
        pg = _sql(sig._build_evasion_window_stmt("postgresql", _ORG, _PIPELINE, start, end))
        assert "runs.organisation_id =" in pg
        assert "runs.pipeline_id =" in pg
        assert "guardrail_summary_json IS NOT NULL" in pg
        assert "guardrail_summary_json ->> 'bound'" in pg
        assert "guardrail_summary_json ->> 'errored'" in pg
        assert "guardrail_summary_json ->> 'unexpected_skips'" in pg
        sq = _sql(sig._build_evasion_window_stmt("sqlite", _ORG, _PIPELINE, start, end))
        assert "json_extract(runs.guardrail_summary_json, '$.bound')" in sq

    def test_bypassed_runs_subquery_predicates(self) -> None:
        start, end = self._bounds()
        subquery = sig._build_bypassed_runs_subquery("postgresql", _ORG, _PIPELINE, start, end)
        sql = _sql(select(subquery.c.run_id))
        assert "run.autonomy_level_applied" in sql
        assert "(audit_events.payload_json ->> 'gate_outcome') IN ('skipped', 'auto_approved')" in sql
        assert "runs.pipeline_id =" in sql
        assert "GROUP BY audit_events.resource_id" in sql

    def test_escape_selects_cover_all_four_conditions(self) -> None:
        start, end = self._bounds()
        bypassed = sig._build_bypassed_runs_subquery("postgresql", _ORG, _PIPELINE, start, end)
        feedback_ids, correction_ids, block_ids, blocked_run_ids = sig._build_escape_selects(_ORG, bypassed)
        feedback_sql = _sql(select(feedback_ids.subquery().c.run_id))
        correction_sql = _sql(select(correction_ids.subquery().c.run_id))
        block_sql = _sql(select(block_ids.subquery().c.run_id))
        blocked_run_sql = _sql(select(blocked_run_ids.subquery().c.run_id))
        assert "JOIN feedback_records" in feedback_sql
        assert "feedback_records.correction_run_id IS NOT NULL" in correction_sql
        assert "policy_gate_decisions.resolved_action =" in block_sql
        assert "'block'" in block_sql
        assert "runs.error_code IN" in blocked_run_sql
        assert "'check.blocked'" in blocked_run_sql

    def test_fired_gate_decisions_stmt(self) -> None:
        start, end = self._bounds()
        pg = _sql(sig._build_fired_gate_decisions_stmt("postgresql", _ORG, _PIPELINE, start, end))
        assert "run.autonomy_level_applied" in pg
        assert "(audit_events.payload_json ->> 'gate_outcome') = 'fired'" in pg
        assert "hitl_claims.review_id = (audit_events.payload_json ->> 'review_id')" in pg
        assert "hitl_claims.decision IN ('approved', 'rejected')" in pg
        assert "hitl_claims.decided_by IS NOT NULL" in pg
        sq = _sql(sig._build_fired_gate_decisions_stmt("sqlite", _ORG, _PIPELINE, start, end))
        assert "json_extract(audit_events.payload_json, '$.gate_outcome') = 'fired'" in sq


# ---------------------------------------------------------------------------
# In-memory SQLite DB tests (real queries + emission)
# ---------------------------------------------------------------------------


@pytest.fixture
async def engine() -> AsyncGenerator[AsyncEngine, None]:
    eng = create_async_engine("sqlite+aiosqlite://", echo=False)
    async with eng.begin() as conn:
        await conn.run_sync(lambda sync_conn: Base.metadata.create_all(sync_conn, tables=_TABLES))
        await conn.exec_driver_sql("PRAGMA foreign_keys = OFF")
    yield eng
    await eng.dispose()


@pytest.fixture
async def session(engine: AsyncEngine) -> AsyncGenerator[AsyncSession, None]:
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as s:
        yield s


async def _seed_org(session: AsyncSession, *, autonomy_gating: bool | None = None, policy_yaml: str | None = None) -> None:
    settings_json: dict[str, Any] = {}
    if autonomy_gating is not None:
        settings_json["feature_overrides"] = {"autonomy_gating": autonomy_gating}
    pin_json = None
    if policy_yaml is not None:
        config_set = load_config_set(policy_yaml)
        pin = GuardrailPin(
            org_id=_ORG,
            applied_hash=hash_config_set(config_set),
            applied_at="2026-01-01T00:00:00+00:00",
            serialized_snapshot=policy_yaml,
            status="clean",
        )
        pin_json = pin.to_json()
    session.add(Organisation(id=_ORG, name="org", slug="org", settings_json=settings_json, otel_config_json={}, guardrail_pins_json=pin_json))
    session.add(Account(id=_ACCOUNT, email="admin@example.com", display_name="Admin"))
    await session.flush()


async def _seed_pipeline(
    session: AsyncSession,
    *,
    default: str = "notify_on_complete",
    earned: str | None = None,
    ceiling: str = "fully_autonomous",
    owner_team_id: uuid.UUID | None = None,
    reliability_owner_id: uuid.UUID | None = None,
) -> None:
    session.add(
        Pipeline(
            id=_PIPELINE,
            organisation_id=_ORG,
            name="pipeline",
            account_id=_ACCOUNT,
            visibility="org",
            default_autonomy_level=default,
            earned_autonomy_level=earned,
            max_autonomy_level=ceiling,
            workspace_id=uuid.uuid4(),
            owner_team_id=owner_team_id,
            reliability_owner_id=reliability_owner_id,
        )
    )
    await session.flush()


async def _add_run(
    session: AsyncSession,
    *,
    run_number: int,
    created_at: datetime,
    guardrail_summary: dict[str, Any] | None = None,
    error_code: str | None = None,
) -> uuid.UUID:
    run_id = uuid.uuid4()
    session.add(
        Run(
            id=run_id,
            organisation_id=_ORG,
            pipeline_id=_PIPELINE,
            snapshot_id=uuid.uuid4(),
            trigger_type="manual",
            run_number=run_number,
            input_hash="h" * 32,
            langgraph_thread_id=f"thread-{run_id}",
            created_at=created_at,
            guardrail_summary_json=guardrail_summary,
            error_code=error_code,
        )
    )
    await session.flush()
    return run_id


async def _add_gate_event(
    session: AsyncSession,
    *,
    run_id: uuid.UUID,
    gate_outcome: str,
    created_at: datetime,
    review_id: str = "rev-1",
) -> None:
    session.add(
        AuditEvent(
            organisation_id=_ORG,
            event_type=sig.AUTONOMY_LEVEL_APPLIED,
            resource_type="run",
            resource_id=run_id,
            payload_json={
                "gate_outcome": gate_outcome,
                "review_id": review_id,
                "autonomy_level": "fully_autonomous",
                "pipeline_id": str(_PIPELINE),
            },
            created_at=created_at,
        )
    )
    await session.flush()


async def _add_feedback(
    session: AsyncSession,
    *,
    run_id: uuid.UUID,
    created_at: datetime,
    handler: str = "human",
    status: str = "pending",
    correction_run_id: uuid.UUID | None = None,
) -> uuid.UUID:
    record_id = uuid.uuid4()
    session.add(
        FeedbackRecord(
            id=record_id,
            organisation_id=_ORG,
            run_id=run_id,
            review_id="rev-1",
            account_id=_ACCOUNT,
            rejection_reason="rejected",
            rejected_output={},
            producing_node_id=uuid.uuid4(),
            feedback_status=status,
            feedback_handler_type=handler,
            correction_run_id=correction_run_id,
            created_at=created_at,
        )
    )
    await session.flush()
    return record_id


async def _add_escalation(session: AsyncSession, *, record_id: uuid.UUID, verdict: str, created_at: datetime) -> None:
    session.add(
        AuditEvent(
            organisation_id=_ORG,
            event_type="guardrail.correction_escalated",
            resource_type="feedback",
            resource_id=record_id,
            payload_json={"verdict": verdict},
            created_at=created_at,
        )
    )
    await session.flush()


async def _shadow_events(session: AsyncSession) -> list[AuditEvent]:
    rows = (
        await session.execute(
            select(AuditEvent).where(
                AuditEvent.event_type.in_((sig.AUTONOMY_DEMOTION_SHADOWED, sig.AUTONOMY_PROMOTION_SHADOWED)),
            )
        )
    ).scalars()
    return list(rows.all())


async def _demotion_events(session: AsyncSession) -> list[AuditEvent]:
    rows = (
        await session.execute(
            select(AuditEvent).where(AuditEvent.event_type == sig.AUTONOMY_DEMOTED),
        )
    ).scalars()
    return list(rows.all())


async def _autonomy_events(session: AsyncSession) -> list[AuditEvent]:
    rows = (
        await session.execute(
            select(AuditEvent).where(
                AuditEvent.event_type.in_(
                    (
                        sig.AUTONOMY_DEMOTED,
                        sig.AUTONOMY_DEMOTION_SHADOWED,
                        sig.AUTONOMY_PROMOTION_SHADOWED,
                    )
                )
            )
        )
    ).scalars()
    return list(rows.all())


async def _pipeline_row(session: AsyncSession) -> Pipeline:
    return (await session.execute(select(Pipeline).where(Pipeline.id == _PIPELINE))).scalar_one()


async def _seed_escape_evidence(session: AsyncSession, *, now: datetime, run_number: int = 1, created_at: datetime | None = None) -> None:
    """Seed one bypassed-gate run with failure feedback (one escape)."""
    stamp = created_at or (now - timedelta(days=1))
    run_id = await _add_run(session, run_number=run_number, created_at=stamp)
    await _add_gate_event(session, run_id=run_id, gate_outcome="skipped", created_at=stamp)
    await _add_feedback(session, run_id=run_id, created_at=stamp + timedelta(minutes=30))


class TestRowLockBound:
    @pytest.mark.asyncio
    async def test_bounds_row_lock_before_pipeline_row_lock(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
        now = datetime(2026, 6, 15, 12, 0, tzinfo=UTC)
        events: list[tuple[str, Any]] = []
        from farna.db.crud import pipeline as pipeline_crud
        from farna.db.crud import row_lock as row_lock_crud

        real_get_pipeline_for_update = pipeline_crud.get_pipeline_for_update

        async def _bound(active_session: Any) -> None:
            events.append(("bound", active_session))

        async def _lock(active_session: Any, pipeline_id: uuid.UUID, *, organisation_id: uuid.UUID | None = None) -> Any:
            events.append(("lock", active_session))
            return await real_get_pipeline_for_update(active_session, pipeline_id, organisation_id=organisation_id)

        monkeypatch.setattr(row_lock_crud, "set_mutation_row_lock_timeout", _bound)
        monkeypatch.setattr(pipeline_crud, "get_pipeline_for_update", _lock)
        async with session.begin():
            await _seed_org(session, policy_yaml=_POLICY_YAML)
            await _seed_pipeline(session)
            report = await sig.evaluate_pipeline_in_session(session, org_id=_ORG, pipeline_id=_PIPELINE, now=now)

        assert report is not None
        assert [name for name, _active_session in events] == ["bound", "lock"]
        assert all(active_session is session for _name, active_session in events)


class TestEscapeJoinAgainstDb:
    @pytest.mark.asyncio
    async def test_escape_join_counts_feedback_correction_and_blocks(self, session: AsyncSession) -> None:
        now = datetime(2026, 6, 15, 12, 0, tzinfo=UTC)
        async with session.begin():
            await _seed_org(session, policy_yaml=_POLICY_YAML)
            await _seed_pipeline(session)
            event_time = now - timedelta(days=2)
            feedback_time = now - timedelta(days=1)

            run_feedback = await _add_run(session, run_number=1, created_at=event_time)
            await _add_gate_event(session, run_id=run_feedback, gate_outcome="skipped", created_at=event_time)
            await _add_feedback(session, run_id=run_feedback, created_at=feedback_time)

            run_correction = await _add_run(session, run_number=2, created_at=event_time)
            await _add_gate_event(session, run_id=run_correction, gate_outcome="auto_approved", created_at=event_time)
            await _add_feedback(session, run_id=run_correction, created_at=feedback_time, correction_run_id=uuid.uuid4())

            run_policy_block = await _add_run(session, run_number=3, created_at=event_time)
            await _add_gate_event(session, run_id=run_policy_block, gate_outcome="skipped", created_at=event_time)
            session.add(
                PolicyGateDecision(
                    id=uuid.uuid4(),
                    organisation_id=_ORG,
                    policy_gate_id=uuid.uuid4(),
                    check_id=uuid.uuid4(),
                    resolved_action="block",
                    run_id=run_policy_block,
                    created_at=feedback_time,
                )
            )

            run_check_blocked = await _add_run(session, run_number=4, created_at=event_time, error_code="check.blocked")
            await _add_gate_event(session, run_id=run_check_blocked, gate_outcome="skipped", created_at=event_time)

            run_clean = await _add_run(session, run_number=5, created_at=event_time)
            await _add_gate_event(session, run_id=run_clean, gate_outcome="skipped", created_at=event_time)

            run_fired = await _add_run(session, run_number=6, created_at=event_time)
            await _add_gate_event(session, run_id=run_fired, gate_outcome="fired", created_at=event_time)

            report = await sig.evaluate_pipeline_in_session(session, org_id=_ORG, pipeline_id=_PIPELINE, now=now)

        assert report is not None
        escapes = report.signals[sig.SIGNAL_ESCAPES]
        assert escapes.sample_size == 5
        assert escapes.details["bypassed_runs"] == 5
        assert escapes.details["escape_runs"] == 4
        assert escapes.details["escape_feedback"] == 2
        assert escapes.details["escape_correction_run"] == 1
        assert escapes.details["escape_downstream_block"] == 2
        assert escapes.value == pytest.approx(0.8)
        assert escapes.rule_fired is True
        assert report.decision == sig.DECISION_DEMOTION
        assert sig.SIGNAL_ESCAPES in report.triggering_signals
        assert report.current_level == "notify_on_complete"
        assert report.proposed_level == "manual_approval"

        events = await _shadow_events(session)
        assert len(events) == 1
        event = events[0]
        assert event.event_type == sig.AUTONOMY_DEMOTION_SHADOWED
        assert event.resource_type == "pipeline"
        assert event.resource_id == _PIPELINE
        payload = event.payload_json
        assert payload["decision"] == sig.DECISION_DEMOTION
        assert payload["mode"] == sig.MODE_SHADOW
        assert payload["policy_hash"] == hash_autonomy_policy(load_config_set(_POLICY_YAML).autonomy_policy)
        assert payload["window"]["days"] == 7
        assert payload["sample_size"] == 5
        assert payload["signals"][sig.SIGNAL_ESCAPES]["value"] == pytest.approx(0.8)
        assert payload["actor"] == "system"
        assert "shadowed" in payload["summary"]

        # No autonomy state changes: the pipeline's earned level is untouched.
        pipeline = (await session.execute(select(Pipeline).where(Pipeline.id == _PIPELINE))).scalar_one()
        assert pipeline.earned_autonomy_level is None

    @pytest.mark.asyncio
    async def test_below_minimum_sample_is_explicit_insufficient_noop(self, session: AsyncSession) -> None:
        now = datetime(2026, 6, 15, 12, 0, tzinfo=UTC)
        strict_yaml = _POLICY_YAML.replace("escape_bypassed_runs: 1", "escape_bypassed_runs: 5")
        async with session.begin():
            await _seed_org(session, policy_yaml=strict_yaml)
            await _seed_pipeline(session)
            run = await _add_run(session, run_number=1, created_at=now - timedelta(days=1))
            await _add_gate_event(session, run_id=run, gate_outcome="skipped", created_at=now - timedelta(days=1))
            await _add_feedback(session, run_id=run, created_at=now - timedelta(hours=1))

            report = await sig.evaluate_pipeline_in_session(session, org_id=_ORG, pipeline_id=_PIPELINE, now=now)

        assert report is not None
        escapes = report.signals[sig.SIGNAL_ESCAPES]
        assert escapes.sufficient_evidence is False
        assert escapes.rule_fired is False
        assert report.decision == sig.DECISION_INSUFFICIENT
        events = await _shadow_events(session)
        assert not events


class TestOtherSignalsAgainstDb:
    @pytest.mark.asyncio
    async def test_persistent_violations_use_corrected_pass_view(self, session: AsyncSession) -> None:
        now = datetime(2026, 6, 15, 12, 0, tzinfo=UTC)
        async with session.begin():
            await _seed_org(session, policy_yaml=_POLICY_YAML)
            await _seed_pipeline(session, default="manual_approval", ceiling="manual_approval")
            run = await _add_run(session, run_number=1, created_at=now - timedelta(days=1))
            exhausted = await _add_feedback(
                session,
                run_id=run,
                created_at=now - timedelta(days=1),
                handler="ai_correction",
                status="escalated",
            )
            await _add_escalation(session, record_id=exhausted, verdict="budget_exhausted", created_at=now - timedelta(days=1))
            other = await _add_feedback(
                session,
                run_id=run,
                created_at=now - timedelta(days=1),
                handler="ai_correction_with_human_review",
                status="escalated",
            )
            await _add_escalation(session, record_id=other, verdict="still_violating", created_at=now - timedelta(days=1))

            report = await sig.evaluate_pipeline_in_session(session, org_id=_ORG, pipeline_id=_PIPELINE, now=now)

        assert report is not None
        persistent = report.signals[sig.SIGNAL_PERSISTENT_VIOLATIONS]
        assert persistent.sample_size == 2
        assert persistent.details["budget_exhausted"] == 1
        assert persistent.value == 0.5
        assert persistent.rule_fired is True
        assert report.decision == sig.DECISION_DEMOTION

    @pytest.mark.asyncio
    async def test_evasion_drift_against_baseline(self, session: AsyncSession) -> None:
        now = datetime(2026, 6, 15, 12, 0, tzinfo=UTC)
        async with session.begin():
            await _seed_org(session, policy_yaml=_POLICY_YAML)
            await _seed_pipeline(session, default="manual_approval", ceiling="manual_approval")
            # Current window (now-7d..now): 3/10 errored.
            await _add_run(
                session,
                run_number=1,
                created_at=now - timedelta(days=1),
                guardrail_summary={"bound": 10, "errored": 3, "unexpected_skips": 0},
            )
            # Baseline window (now-14d..now-7d): 0/10 errored.
            await _add_run(
                session,
                run_number=2,
                created_at=now - timedelta(days=10),
                guardrail_summary={"bound": 10, "errored": 0, "unexpected_skips": 0},
            )
            report = await sig.evaluate_pipeline_in_session(session, org_id=_ORG, pipeline_id=_PIPELINE, now=now)

        assert report is not None
        evasion = report.signals[sig.SIGNAL_EVASION_DRIFT]
        assert evasion.sample_size == 1
        assert evasion.value == pytest.approx(0.3)
        assert evasion.details["baseline_errored_rate"] == 0.0
        assert evasion.details["drift_indicator"] == "drift"
        assert evasion.rule_fired is True

    @pytest.mark.asyncio
    async def test_fired_gate_human_rejection_rate(self, session: AsyncSession) -> None:
        now = datetime(2026, 6, 15, 12, 0, tzinfo=UTC)
        async with session.begin():
            await _seed_org(session, policy_yaml=_POLICY_YAML)
            await _seed_pipeline(session, default="manual_approval", ceiling="notify_on_complete")

            def add_fired_claim(*, review_id: str, decision: str | None, decided_by: uuid.UUID | None) -> None:
                run_id = uuid.uuid4()
                session.add(
                    AuditEvent(
                        organisation_id=_ORG,
                        event_type=sig.AUTONOMY_LEVEL_APPLIED,
                        resource_type="run",
                        resource_id=run_id,
                        payload_json={"gate_outcome": "fired", "review_id": review_id},
                        created_at=now - timedelta(days=1),
                    )
                )
                session.add(
                    HitlClaim(
                        organisation_id=_ORG,
                        run_id=run_id,
                        pipeline_id=_PIPELINE,
                        review_id=review_id,
                        decision=decision,
                        decided_by=decided_by,
                        expires_at=now,
                    )
                )

            add_fired_claim(review_id="approved-gate", decision="approved", decided_by=_ACCOUNT)
            add_fired_claim(review_id="rejected-gate", decision="rejected", decided_by=_ACCOUNT)
            add_fired_claim(review_id="manual-gate", decision="deliver_manual", decided_by=_ACCOUNT)
            add_fired_claim(review_id="system-gate", decision="rejected", decided_by=None)
            add_fired_claim(review_id="open-gate", decision=None, decided_by=None)
            await session.flush()

            report = await sig.evaluate_pipeline_in_session(session, org_id=_ORG, pipeline_id=_PIPELINE, now=now)

        assert report is not None
        human = report.signals[sig.SIGNAL_HUMAN_REJECTION]
        assert human.sample_size == 2
        assert human.value == 0.5
        assert human.rule_fired is True
        assert report.decision == sig.DECISION_PROMOTION
        assert report.triggering_signals == [sig.SIGNAL_HUMAN_REJECTION]
        assert report.proposed_level == "notify_on_complete"
        events = await _shadow_events(session)
        assert len(events) == 1
        assert events[0].event_type == sig.AUTONOMY_PROMOTION_SHADOWED

    @pytest.mark.asyncio
    async def test_missing_pipeline_returns_none(self, session: AsyncSession) -> None:
        now = datetime(2026, 6, 15, 12, 0, tzinfo=UTC)
        async with session.begin():
            await _seed_org(session, policy_yaml=_POLICY_YAML)
            report = await sig.evaluate_pipeline_in_session(session, org_id=_ORG, pipeline_id=uuid.uuid4(), now=now)
        assert report is None
        assert not await _shadow_events(session)

    @pytest.mark.asyncio
    async def test_no_policy_pin_uses_default_policy(self, session: AsyncSession) -> None:
        now = datetime(2026, 6, 15, 12, 0, tzinfo=UTC)
        async with session.begin():
            await _seed_org(session)  # no applied guardrail policy
            await _seed_pipeline(session)
            report = await sig.evaluate_pipeline_in_session(session, org_id=_ORG, pipeline_id=_PIPELINE, now=now)
        assert report is not None
        assert report.policy == AutonomyPolicy()
        assert report.decision == sig.DECISION_INSUFFICIENT


class TestFlagGatingAndFailOpen:
    @pytest.mark.asyncio
    async def test_flag_off_skips_evaluation(self, engine: AsyncEngine) -> None:
        now = datetime(2026, 6, 15, 12, 0, tzinfo=UTC)
        maker = async_sessionmaker(engine, expire_on_commit=False)
        async with maker() as session, session.begin():
            await _seed_org(session, autonomy_gating=False, policy_yaml=_POLICY_YAML)
            await _seed_pipeline(session)
            run = await _add_run(session, run_number=1, created_at=now - timedelta(days=1), error_code="check.blocked")
            await _add_gate_event(session, run_id=run, gate_outcome="skipped", created_at=now - timedelta(days=1))
        notifier = AsyncMock()
        report = await sig.run_autonomy_shadow_evaluation(lambda: maker(), org_id=_ORG, pipeline_id=_PIPELINE, now=now, notifier=notifier)
        assert report is None
        notifier.dispatch_event.assert_not_awaited()
        async with maker() as session:
            assert not await _shadow_events(session)
            assert not await _demotion_events(session)
            pipeline = await _pipeline_row(session)
            assert pipeline.earned_autonomy_level is None
            assert pipeline.earned_autonomy_updated_at is None
            assert not await _autonomy_events(session)

    @pytest.mark.asyncio
    async def test_flag_on_runs_evaluation_and_enforces_demotion(self, engine: AsyncEngine) -> None:
        now = datetime(2026, 6, 15, 12, 0, tzinfo=UTC)
        maker = async_sessionmaker(engine, expire_on_commit=False)
        async with maker() as session, session.begin():
            await _seed_org(session, autonomy_gating=True, policy_yaml=_POLICY_YAML)
            await _seed_pipeline(session)
            run = await _add_run(session, run_number=1, created_at=now - timedelta(days=1))
            await _add_gate_event(session, run_id=run, gate_outcome="skipped", created_at=now - timedelta(days=1))
            await _add_feedback(session, run_id=run, created_at=now - timedelta(hours=1))
        notifier = AsyncMock()
        report = await sig.run_autonomy_shadow_evaluation(lambda: maker(), org_id=_ORG, pipeline_id=_PIPELINE, now=now, notifier=notifier)
        assert report is not None
        assert report.decision == sig.DECISION_DEMOTION
        assert report.demotion_applied is True
        notifier.dispatch_event.assert_awaited_once()
        async with maker() as session:
            assert not await _shadow_events(session)
            events = await _demotion_events(session)
            assert len(events) == 1
            pipeline = await _pipeline_row(session)
            assert pipeline.earned_autonomy_level == "manual_approval"

    @pytest.mark.asyncio
    async def test_instance_kill_switch_suppresses_flag_even_with_org_override(self, engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch) -> None:
        from farna.core import feature_flags as ff

        now = datetime(2026, 6, 15, 12, 0, tzinfo=UTC)
        maker = async_sessionmaker(engine, expire_on_commit=False)
        async with maker() as session, session.begin():
            await _seed_org(session, autonomy_gating=True, policy_yaml=_POLICY_YAML)
            await _seed_pipeline(session)
            run = await _add_run(session, run_number=1, created_at=now - timedelta(days=1))
            await _add_gate_event(session, run_id=run, gate_outcome="skipped", created_at=now - timedelta(days=1))
            await _add_feedback(session, run_id=run, created_at=now - timedelta(hours=1))

        registry = ff.FeatureFlagRegistry(current_tier="community")
        registry._catalog_backed = False
        monkeypatch.setattr(ff, "get_registry", lambda: registry)

        # Durable per-install kill switch: the org override cannot re-enable it.
        notifier = AsyncMock()
        registry._apply_catalog_availability([{"name": sig.AUTONOMY_GATING_FLAG, "is_active": False}])
        killed_report = await sig.run_autonomy_shadow_evaluation(lambda: maker(), org_id=_ORG, pipeline_id=_PIPELINE, now=now, notifier=notifier)
        assert killed_report is None
        notifier.dispatch_event.assert_not_awaited()
        async with maker() as session:
            assert not await _shadow_events(session)
            assert not await _demotion_events(session)
            pipeline = await _pipeline_row(session)
            assert pipeline.earned_autonomy_level is None

        # An available instance still honours the org override.
        registry._apply_catalog_availability([{"name": sig.AUTONOMY_GATING_FLAG, "is_active": True}])
        report = await sig.run_autonomy_shadow_evaluation(lambda: maker(), org_id=_ORG, pipeline_id=_PIPELINE, now=now, notifier=notifier)
        assert report is not None
        assert report.decision == sig.DECISION_DEMOTION
        assert report.demotion_applied is True
        async with maker() as session:
            assert len(await _demotion_events(session)) == 1
            pipeline = await _pipeline_row(session)
            assert pipeline.earned_autonomy_level == "manual_approval"

    @pytest.mark.asyncio
    async def test_flag_read_error_fails_open(self, engine: AsyncEngine) -> None:
        now = datetime(2026, 6, 15, 12, 0, tzinfo=UTC)
        maker = async_sessionmaker(engine, expire_on_commit=False)
        async with maker() as session, session.begin():
            await _seed_org(session, policy_yaml=_POLICY_YAML)
            await _seed_pipeline(session)
        # A malformed settings_json cannot enable the flag; evaluate still returns
        # cleanly (no raise) and leaves no shadow event.
        async with maker() as session, session.begin():
            org = (await session.execute(select(Organisation).where(Organisation.id == _ORG))).scalar_one()
            org.settings_json = {"feature_overrides": "not-a-dict"}
        report = await sig.run_autonomy_shadow_evaluation(lambda: maker(), org_id=_ORG, pipeline_id=_PIPELINE, now=now)
        assert report is None

    @pytest.mark.asyncio
    async def test_missing_dependencies_and_exception_are_fail_open(self, engine: AsyncEngine) -> None:
        assert await sig.run_autonomy_shadow_evaluation(None, org_id=_ORG, pipeline_id=_PIPELINE) is None
        assert await sig.run_autonomy_shadow_evaluation(lambda: None, org_id=None, pipeline_id=_PIPELINE) is None
        assert await sig.run_autonomy_shadow_evaluation(lambda: None, org_id=_ORG, pipeline_id=None) is None

        def _exploding_factory() -> Any:
            raise RuntimeError("boom")

        assert await sig.run_autonomy_shadow_evaluation(_exploding_factory, org_id=_ORG, pipeline_id=_PIPELINE) is None

    @pytest.mark.asyncio
    async def test_contended_pipeline_lock_timeout_is_logged_and_isolated(
        self,
        engine: AsyncEngine,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        now = datetime(2026, 6, 15, 12, 0, tzinfo=UTC)
        maker = async_sessionmaker(engine, expire_on_commit=False)
        async with maker() as session, session.begin():
            await _seed_org(session, autonomy_gating=True, policy_yaml=_POLICY_YAML)
            await _seed_pipeline(session, default="fully_autonomous", ceiling="fully_autonomous")

        async def _lock_timeout(*_args: Any, **_kwargs: Any) -> Any:
            raise OperationalError("SELECT ... FOR UPDATE", {}, Exception("canceling statement due to lock timeout"))

        monkeypatch.setattr("farna.db.crud.pipeline.get_pipeline_for_update", _lock_timeout)
        with caplog.at_level("ERROR", logger="farna.core.run_context.autonomy_signals"):
            report = await sig.run_autonomy_shadow_evaluation(lambda: maker(), org_id=_ORG, pipeline_id=_PIPELINE, now=now)

        assert report is None
        assert "autonomy_signals.evaluation_failed" in caplog.text

    @pytest.mark.asyncio
    async def test_enabled_with_missing_pipeline_returns_none(self, engine: AsyncEngine) -> None:
        maker = async_sessionmaker(engine, expire_on_commit=False)
        async with maker() as session, session.begin():
            await _seed_org(session, autonomy_gating=True, policy_yaml=_POLICY_YAML)
        report = await sig.run_autonomy_shadow_evaluation(lambda: maker(), org_id=_ORG, pipeline_id=_PIPELINE)
        assert report is None


class TestEnforcedDemotion:
    @pytest.mark.asyncio
    async def test_demotes_one_step_with_full_evidence_and_notifies_reliability_owner(self, engine: AsyncEngine) -> None:
        now = datetime(2026, 6, 15, 12, 0, tzinfo=UTC)
        owner_team_id = uuid.uuid4()
        reliability_owner_id = uuid.uuid4()
        maker = async_sessionmaker(engine, expire_on_commit=False)
        async with maker() as session, session.begin():
            await _seed_org(session, autonomy_gating=True, policy_yaml=_POLICY_YAML)
            await _seed_pipeline(
                session,
                default="fully_autonomous",
                ceiling="fully_autonomous",
                owner_team_id=owner_team_id,
                reliability_owner_id=reliability_owner_id,
            )
            await _seed_escape_evidence(session, now=now)
        notifier = AsyncMock()
        report = await sig.run_autonomy_shadow_evaluation(lambda: maker(), org_id=_ORG, pipeline_id=_PIPELINE, now=now, notifier=notifier)

        assert report is not None
        assert report.mode == sig.MODE_ENFORCED
        assert report.decision == sig.DECISION_DEMOTION
        assert report.demotion_applied is True
        assert report.current_level == "fully_autonomous"
        assert report.proposed_level == "notify_on_complete"

        async with maker() as session:
            pipeline = await _pipeline_row(session)
            assert pipeline.earned_autonomy_level == "notify_on_complete"
            assert pipeline.earned_autonomy_updated_at is not None
            events = await _demotion_events(session)
            assert len(events) == 1
            event = events[0]
            assert event.resource_type == "pipeline"
            assert event.resource_id == _PIPELINE
            payload = event.payload_json
            assert payload["mode"] == sig.MODE_ENFORCED
            assert payload["decision"] == sig.DECISION_DEMOTION
            assert payload["previous_level"] == "fully_autonomous"
            assert payload["new_level"] == "notify_on_complete"
            assert payload["current_level"] == "fully_autonomous"
            assert payload["proposed_level"] == "notify_on_complete"
            assert payload["triggering_signals"] == [sig.SIGNAL_ESCAPES]
            assert payload["policy_hash"] == hash_autonomy_policy(load_config_set(_POLICY_YAML).autonomy_policy)
            assert payload["window"]["days"] == 7
            assert payload["window"]["start"] == report.window_start.isoformat()
            assert payload["window"]["end"] == report.window_end.isoformat()
            assert payload["sample_size"] == 1
            assert payload["signals"][sig.SIGNAL_ESCAPES]["value"] == pytest.approx(1.0)
            assert payload["cooldown_days"] == 3
            assert payload["demoted_at"] == now.isoformat()
            assert payload["cooldown_until"] == (now + timedelta(days=3)).isoformat()
            assert len(payload["evidence_fingerprint"]) == 64
            assert payload["decision_metadata"]["evidence_fingerprint"] == payload["evidence_fingerprint"]
            assert payload["decision_metadata"]["cooldown_days"] == 3
            assert payload["decision_metadata"]["policy_hash"] == payload["policy_hash"]
            assert payload["actor"] == "system"
            assert "demoted" in payload["summary"]

        notifier.dispatch_event.assert_awaited_once()
        args = notifier.dispatch_event.await_args.args
        assert args[0] == _ORG
        assert args[1] == "autonomy_demoted"
        sent_payload = args[2]
        assert sent_payload["pipeline_id"] == str(_PIPELINE)
        assert sent_payload["pipeline_name"] == "pipeline"
        assert sent_payload["previous_level"] == "fully_autonomous"
        assert sent_payload["new_level"] == "notify_on_complete"
        assert sent_payload["triggering_signals"] == [sig.SIGNAL_ESCAPES]
        assert sent_payload["policy_hash_short"] == report.policy_hash[:12]
        assert sent_payload["reliability_owner_id"] == str(reliability_owner_id)
        assert sent_payload["owner_team_id"] == str(owner_team_id)
        assert notifier.dispatch_event.await_args.kwargs["team_id"] == owner_team_id
        assert notifier.dispatch_event.await_args.kwargs["target_user_id"] == reliability_owner_id

    @pytest.mark.asyncio
    async def test_falls_back_to_owner_team_when_reliability_owner_absent(self, engine: AsyncEngine) -> None:
        now = datetime(2026, 6, 15, 12, 0, tzinfo=UTC)
        owner_team_id = uuid.uuid4()
        maker = async_sessionmaker(engine, expire_on_commit=False)
        async with maker() as session, session.begin():
            await _seed_org(session, autonomy_gating=True, policy_yaml=_POLICY_YAML)
            await _seed_pipeline(
                session,
                default="fully_autonomous",
                ceiling="fully_autonomous",
                owner_team_id=owner_team_id,
                reliability_owner_id=None,
            )
            await _seed_escape_evidence(session, now=now)
        notifier = AsyncMock()
        report = await sig.run_autonomy_shadow_evaluation(lambda: maker(), org_id=_ORG, pipeline_id=_PIPELINE, now=now, notifier=notifier)

        assert report is not None
        assert report.demotion_applied is True
        notifier.dispatch_event.assert_awaited_once()
        kwargs = notifier.dispatch_event.await_args.kwargs
        assert kwargs["team_id"] == owner_team_id
        assert kwargs["target_user_id"] is None

    @pytest.mark.asyncio
    async def test_floor_at_manual_approval_changes_nothing_and_emits_nothing(self, engine: AsyncEngine) -> None:
        now = datetime(2026, 6, 15, 12, 0, tzinfo=UTC)
        maker = async_sessionmaker(engine, expire_on_commit=False)
        async with maker() as session, session.begin():
            await _seed_org(session, autonomy_gating=True, policy_yaml=_POLICY_YAML)
            await _seed_pipeline(session, default="manual_approval", ceiling="fully_autonomous")
            await _seed_escape_evidence(session, now=now)
        notifier = AsyncMock()
        report = await sig.run_autonomy_shadow_evaluation(lambda: maker(), org_id=_ORG, pipeline_id=_PIPELINE, now=now, notifier=notifier)

        assert report is not None
        assert report.decision == sig.DECISION_DEMOTION
        assert report.current_level == "manual_approval"
        assert report.proposed_level == "manual_approval"
        assert report.demotion_applied is False
        notifier.dispatch_event.assert_not_awaited()
        async with maker() as session:
            pipeline = await _pipeline_row(session)
            assert pipeline.earned_autonomy_level is None
            assert pipeline.earned_autonomy_updated_at is None
            assert not await _demotion_events(session)

    @pytest.mark.asyncio
    async def test_same_evidence_does_not_double_demote_across_moving_windows(self, engine: AsyncEngine) -> None:
        now = datetime(2026, 6, 15, 12, 0, tzinfo=UTC)
        maker = async_sessionmaker(engine, expire_on_commit=False)
        async with maker() as session, session.begin():
            await _seed_org(session, autonomy_gating=True, policy_yaml=_POLICY_YAML)
            await _seed_pipeline(session, default="fully_autonomous", ceiling="fully_autonomous")
            await _seed_escape_evidence(session, now=now)
        first_notifier = AsyncMock()
        first = await sig.run_autonomy_shadow_evaluation(lambda: maker(), org_id=_ORG, pipeline_id=_PIPELINE, now=now, notifier=first_notifier)
        assert first is not None
        assert first.demotion_applied is True

        second_notifier = AsyncMock()
        later = now + timedelta(hours=2)
        second = await sig.run_autonomy_shadow_evaluation(lambda: maker(), org_id=_ORG, pipeline_id=_PIPELINE, now=later, notifier=second_notifier)
        assert second is not None
        assert second.decision == sig.DECISION_DEMOTION
        assert second.demotion_applied is False
        assert second.window_end == later
        second_notifier.dispatch_event.assert_not_awaited()
        async with maker() as session:
            pipeline = await _pipeline_row(session)
            assert pipeline.earned_autonomy_level == "notify_on_complete"
            assert len(await _demotion_events(session)) == 1

    @pytest.mark.asyncio
    async def test_non_triggering_human_gate_change_does_not_rearm_fingerprint(self, engine: AsyncEngine) -> None:
        now = datetime(2026, 6, 15, 12, 0, tzinfo=UTC)
        maker = async_sessionmaker(engine, expire_on_commit=False)
        async with maker() as session, session.begin():
            await _seed_org(session, autonomy_gating=True, policy_yaml=_POLICY_YAML)
            await _seed_pipeline(session, default="fully_autonomous", ceiling="fully_autonomous")
            await _seed_escape_evidence(session, now=now)
        first = await sig.run_autonomy_shadow_evaluation(lambda: maker(), org_id=_ORG, pipeline_id=_PIPELINE, now=now, notifier=AsyncMock())
        assert first is not None
        assert first.demotion_applied is True

        # A human decision on a fired gate moves only the non-triggering
        # human-rejection signal; the escape evidence is byte-identical.
        async with maker() as session, session.begin():
            run_id = await _add_run(session, run_number=2, created_at=now - timedelta(minutes=30))
            await _add_gate_event(
                session,
                run_id=run_id,
                gate_outcome="fired",
                created_at=now - timedelta(minutes=30),
                review_id="fired-gate-1",
            )
            session.add(
                HitlClaim(
                    organisation_id=_ORG,
                    run_id=run_id,
                    pipeline_id=_PIPELINE,
                    review_id="fired-gate-1",
                    decision="approved",
                    decided_by=_ACCOUNT,
                    expires_at=now,
                )
            )
            await session.flush()

        second_notifier = AsyncMock()
        second = await sig.run_autonomy_shadow_evaluation(
            lambda: maker(),
            org_id=_ORG,
            pipeline_id=_PIPELINE,
            now=now + timedelta(hours=1),
            notifier=second_notifier,
        )
        assert second is not None
        assert first.signals[sig.SIGNAL_HUMAN_REJECTION].sample_size == 0
        assert second.signals[sig.SIGNAL_HUMAN_REJECTION].sample_size == 1
        assert second.decision == sig.DECISION_DEMOTION
        assert second.triggering_signals == [sig.SIGNAL_ESCAPES]
        assert sig._evidence_fingerprint(second) == sig._evidence_fingerprint(first)
        assert second.demotion_applied is False
        second_notifier.dispatch_event.assert_not_awaited()
        async with maker() as session:
            pipeline = await _pipeline_row(session)
            assert pipeline.earned_autonomy_level == "notify_on_complete"
            assert len(await _demotion_events(session)) == 1

    @pytest.mark.asyncio
    async def test_new_evidence_after_demotion_demotes_again(self, engine: AsyncEngine) -> None:
        now = datetime(2026, 6, 15, 12, 0, tzinfo=UTC)
        maker = async_sessionmaker(engine, expire_on_commit=False)
        async with maker() as session, session.begin():
            await _seed_org(session, autonomy_gating=True, policy_yaml=_POLICY_YAML)
            await _seed_pipeline(session, default="fully_autonomous", ceiling="fully_autonomous")
            await _seed_escape_evidence(session, now=now)
        first = await sig.run_autonomy_shadow_evaluation(lambda: maker(), org_id=_ORG, pipeline_id=_PIPELINE, now=now, notifier=AsyncMock())
        assert first is not None
        assert first.demotion_applied is True

        # A genuinely newer escape lands after the first evaluation.
        async with maker() as session, session.begin():
            await _seed_escape_evidence(session, now=now, run_number=2, created_at=now + timedelta(hours=1))
        second = await sig.run_autonomy_shadow_evaluation(lambda: maker(), org_id=_ORG, pipeline_id=_PIPELINE, now=now + timedelta(hours=2), notifier=AsyncMock())
        assert second is not None
        assert second.demotion_applied is True
        assert sig._evidence_fingerprint(second) != sig._evidence_fingerprint(first)
        async with maker() as session:
            pipeline = await _pipeline_row(session)
            assert pipeline.earned_autonomy_level == "manual_approval"
            assert len(await _demotion_events(session)) == 2

    @pytest.mark.asyncio
    async def test_clean_bypassed_run_window_attrition_does_not_rearm_fingerprint(self, engine: AsyncEngine) -> None:
        now = datetime(2026, 6, 15, 12, 0, tzinfo=UTC)
        maker = async_sessionmaker(engine, expire_on_commit=False)
        async with maker() as session, session.begin():
            await _seed_org(session, autonomy_gating=True, policy_yaml=_POLICY_YAML)
            await _seed_pipeline(session, default="fully_autonomous", ceiling="fully_autonomous")
            # A clean bypassed run near the window edge that ages out within a day.
            clean_id = await _add_run(session, run_number=1, created_at=now - timedelta(days=6, hours=12))
            await _add_gate_event(session, run_id=clean_id, gate_outcome="skipped", created_at=now - timedelta(days=6, hours=12))
            # Three escape runs inside the window for both evaluations.
            for index in range(3):
                escape_id = await _add_run(session, run_number=10 + index, created_at=now - timedelta(days=1))
                await _add_gate_event(session, run_id=escape_id, gate_outcome="skipped", created_at=now - timedelta(days=1))
                await _add_feedback(session, run_id=escape_id, created_at=now - timedelta(days=1) + timedelta(minutes=30))

        first_notifier = AsyncMock()
        first = await sig.run_autonomy_shadow_evaluation(lambda: maker(), org_id=_ORG, pipeline_id=_PIPELINE, now=now, notifier=first_notifier)
        assert first is not None
        assert first.decision == sig.DECISION_DEMOTION
        assert first.demotion_applied is True
        assert first.signals[sig.SIGNAL_ESCAPES].details["bypassed_runs"] == 4
        first_notifier.dispatch_event.assert_awaited_once()

        second_notifier = AsyncMock()
        later = now + timedelta(days=1)
        second = await sig.run_autonomy_shadow_evaluation(lambda: maker(), org_id=_ORG, pipeline_id=_PIPELINE, now=later, notifier=second_notifier)
        assert second is not None
        assert second.decision == sig.DECISION_DEMOTION
        assert second.triggering_signals == [sig.SIGNAL_ESCAPES]
        assert second.signals[sig.SIGNAL_ESCAPES].details["bypassed_runs"] == 3
        assert sig._evidence_fingerprint(second) == sig._evidence_fingerprint(first)
        assert second.demotion_applied is False
        second_notifier.dispatch_event.assert_not_awaited()
        async with maker() as session:
            pipeline = await _pipeline_row(session)
            assert pipeline.earned_autonomy_level == "notify_on_complete"
            assert len(await _demotion_events(session)) == 1

    @pytest.mark.asyncio
    async def test_clean_correction_window_attrition_does_not_rearm_persistent_violation_fingerprint(self, engine: AsyncEngine) -> None:
        now = datetime(2026, 6, 15, 12, 0, tzinfo=UTC)
        maker = async_sessionmaker(engine, expire_on_commit=False)
        async with maker() as session, session.begin():
            await _seed_org(session, autonomy_gating=True, policy_yaml=_POLICY_YAML)
            await _seed_pipeline(session, default="fully_autonomous", ceiling="fully_autonomous")
            incident_run = await _add_run(session, run_number=1, created_at=now - timedelta(days=1))
            exhausted = await _add_feedback(
                session,
                run_id=incident_run,
                created_at=now - timedelta(days=1),
                handler="ai_correction",
                status="escalated",
            )
            await _add_escalation(session, record_id=exhausted, verdict="budget_exhausted", created_at=now - timedelta(days=1))
            clean_run = await _add_run(session, run_number=2, created_at=now - timedelta(days=6, hours=12))
            await _add_feedback(
                session,
                run_id=clean_run,
                created_at=now - timedelta(days=6, hours=12),
                handler="ai_correction",
                status="resolved",
            )

        first = await sig.run_autonomy_shadow_evaluation(lambda: maker(), org_id=_ORG, pipeline_id=_PIPELINE, now=now, notifier=AsyncMock())
        assert first is not None
        assert first.decision == sig.DECISION_DEMOTION
        assert first.demotion_applied is True
        assert first.signals[sig.SIGNAL_PERSISTENT_VIOLATIONS].details["corrections_total"] == 2

        second_notifier = AsyncMock()
        second = await sig.run_autonomy_shadow_evaluation(lambda: maker(), org_id=_ORG, pipeline_id=_PIPELINE, now=now + timedelta(days=1), notifier=second_notifier)
        assert second is not None
        assert second.decision == sig.DECISION_DEMOTION
        assert second.triggering_signals == [sig.SIGNAL_PERSISTENT_VIOLATIONS]
        assert second.signals[sig.SIGNAL_PERSISTENT_VIOLATIONS].details["corrections_total"] == 1
        assert sig._evidence_fingerprint(second) == sig._evidence_fingerprint(first)
        assert second.demotion_applied is False
        second_notifier.dispatch_event.assert_not_awaited()
        async with maker() as session:
            pipeline = await _pipeline_row(session)
            assert pipeline.earned_autonomy_level == "notify_on_complete"
            assert len(await _demotion_events(session)) == 1

    @pytest.mark.asyncio
    async def test_clean_run_window_attrition_does_not_rearm_evasion_drift_fingerprint(self, engine: AsyncEngine) -> None:
        now = datetime(2026, 6, 15, 12, 0, tzinfo=UTC)
        maker = async_sessionmaker(engine, expire_on_commit=False)
        async with maker() as session, session.begin():
            await _seed_org(session, autonomy_gating=True, policy_yaml=_POLICY_YAML)
            await _seed_pipeline(session, default="fully_autonomous", ceiling="fully_autonomous")
            await _add_run(
                session,
                run_number=1,
                created_at=now - timedelta(days=1),
                guardrail_summary={"bound": 10, "errored": 3, "unexpected_skips": 0},
            )
            await _add_run(
                session,
                run_number=2,
                created_at=now - timedelta(days=6, hours=12),
                guardrail_summary={"bound": 10, "errored": 0, "unexpected_skips": 0},
            )
            await _add_run(
                session,
                run_number=3,
                created_at=now - timedelta(days=10),
                guardrail_summary={"bound": 10, "errored": 0, "unexpected_skips": 0},
            )

        first = await sig.run_autonomy_shadow_evaluation(lambda: maker(), org_id=_ORG, pipeline_id=_PIPELINE, now=now, notifier=AsyncMock())
        assert first is not None
        assert first.decision == sig.DECISION_DEMOTION
        assert first.triggering_signals == [sig.SIGNAL_EVASION_DRIFT]
        assert first.demotion_applied is True
        assert first.signals[sig.SIGNAL_EVASION_DRIFT].value == pytest.approx(0.15)

        second_notifier = AsyncMock()
        second = await sig.run_autonomy_shadow_evaluation(lambda: maker(), org_id=_ORG, pipeline_id=_PIPELINE, now=now + timedelta(days=1), notifier=second_notifier)
        assert second is not None
        assert second.decision == sig.DECISION_DEMOTION
        assert second.triggering_signals == [sig.SIGNAL_EVASION_DRIFT]
        assert second.signals[sig.SIGNAL_EVASION_DRIFT].value == pytest.approx(0.3)
        assert sig._evidence_fingerprint(second) == sig._evidence_fingerprint(first)
        assert second.demotion_applied is False
        second_notifier.dispatch_event.assert_not_awaited()
        async with maker() as session:
            pipeline = await _pipeline_row(session)
            assert pipeline.earned_autonomy_level == "notify_on_complete"
            assert len(await _demotion_events(session)) == 1

    @pytest.mark.asyncio
    async def test_escape_incident_window_attrition_does_not_double_demote(self, engine: AsyncEngine) -> None:
        now = datetime(2026, 6, 15, 12, 0, tzinfo=UTC)
        maker = async_sessionmaker(engine, expire_on_commit=False)
        async with maker() as session, session.begin():
            await _seed_org(session, autonomy_gating=True, policy_yaml=_POLICY_YAML)
            await _seed_pipeline(session, default="fully_autonomous", ceiling="fully_autonomous")
            # R1 ages out within a day; R2 remains in the window.
            old_stamp = now - timedelta(days=6, hours=12)
            r1 = await _add_run(session, run_number=1, created_at=old_stamp)
            await _add_gate_event(session, run_id=r1, gate_outcome="skipped", created_at=old_stamp)
            await _add_feedback(session, run_id=r1, created_at=old_stamp + timedelta(minutes=30))
            recent_stamp = now - timedelta(days=1)
            r2 = await _add_run(session, run_number=2, created_at=recent_stamp)
            await _add_gate_event(session, run_id=r2, gate_outcome="skipped", created_at=recent_stamp)
            await _add_feedback(session, run_id=r2, created_at=recent_stamp + timedelta(minutes=30))

        first_notifier = AsyncMock()
        first = await sig.run_autonomy_shadow_evaluation(lambda: maker(), org_id=_ORG, pipeline_id=_PIPELINE, now=now, notifier=first_notifier)
        assert first is not None
        assert first.decision == sig.DECISION_DEMOTION
        assert first.demotion_applied is True
        assert first.signals[sig.SIGNAL_ESCAPES].details["bypassed_runs"] == 2
        assert first.signals[sig.SIGNAL_ESCAPES].details["escape_runs"] == 2
        assert first.incident_identities[sig.SIGNAL_ESCAPES] == tuple(sorted((f"{r1}:feedback", f"{r2}:feedback")))
        first_notifier.dispatch_event.assert_awaited_once()

        second_notifier = AsyncMock()
        second = await sig.run_autonomy_shadow_evaluation(lambda: maker(), org_id=_ORG, pipeline_id=_PIPELINE, now=now + timedelta(days=1), notifier=second_notifier)
        assert second is not None
        assert second.decision == sig.DECISION_DEMOTION
        assert second.triggering_signals == [sig.SIGNAL_ESCAPES]
        assert second.signals[sig.SIGNAL_ESCAPES].details["bypassed_runs"] == 1
        assert second.signals[sig.SIGNAL_ESCAPES].details["escape_runs"] == 1
        assert second.incident_identities[sig.SIGNAL_ESCAPES] == (f"{r2}:feedback",)
        assert sig._evidence_fingerprint(second) != sig._evidence_fingerprint(first)
        assert second.demotion_applied is False
        second_notifier.dispatch_event.assert_not_awaited()
        async with maker() as session:
            pipeline = await _pipeline_row(session)
            assert pipeline.earned_autonomy_level == "notify_on_complete"
            events = await _demotion_events(session)
            assert len(events) == 1
            payload = events[0].payload_json
            expected_triggering = sorted((f"{sig.SIGNAL_ESCAPES}:{r1}:feedback", f"{sig.SIGNAL_ESCAPES}:{r2}:feedback"))
            assert payload["triggering_incident_identities"] == expected_triggering
            assert payload["covered_incident_identities"] == expected_triggering
            assert payload["decision_metadata"]["triggering_incident_identities"] == expected_triggering
            assert payload["decision_metadata"]["covered_incident_identities"] == expected_triggering

    @pytest.mark.asyncio
    async def test_persistent_violation_incident_attrition_does_not_double_demote(self, engine: AsyncEngine) -> None:
        now = datetime(2026, 6, 15, 12, 0, tzinfo=UTC)
        maker = async_sessionmaker(engine, expire_on_commit=False)
        stamps = (now - timedelta(days=6, hours=12), now - timedelta(days=1))
        async with maker() as session, session.begin():
            await _seed_org(session, autonomy_gating=True, policy_yaml=_POLICY_YAML)
            await _seed_pipeline(session, default="fully_autonomous", ceiling="fully_autonomous")
            for index, stamp in enumerate(stamps, start=1):
                run = await _add_run(session, run_number=index, created_at=stamp)
                feedback = await _add_feedback(
                    session,
                    run_id=run,
                    created_at=stamp,
                    handler="ai_correction",
                    status="escalated",
                )
                await _add_escalation(session, record_id=feedback, verdict="budget_exhausted", created_at=stamp)

        first = await sig.run_autonomy_shadow_evaluation(lambda: maker(), org_id=_ORG, pipeline_id=_PIPELINE, now=now, notifier=AsyncMock())
        assert first is not None
        assert first.decision == sig.DECISION_DEMOTION
        assert first.demotion_applied is True
        assert first.signals[sig.SIGNAL_PERSISTENT_VIOLATIONS].details["budget_exhausted"] == 2
        assert first.signals[sig.SIGNAL_PERSISTENT_VIOLATIONS].details["corrections_total"] == 2
        assert len(first.incident_identities[sig.SIGNAL_PERSISTENT_VIOLATIONS]) == 2

        second_notifier = AsyncMock()
        second = await sig.run_autonomy_shadow_evaluation(lambda: maker(), org_id=_ORG, pipeline_id=_PIPELINE, now=now + timedelta(days=1), notifier=second_notifier)
        assert second is not None
        assert second.decision == sig.DECISION_DEMOTION
        assert second.triggering_signals == [sig.SIGNAL_PERSISTENT_VIOLATIONS]
        assert second.signals[sig.SIGNAL_PERSISTENT_VIOLATIONS].details["budget_exhausted"] == 1
        assert second.signals[sig.SIGNAL_PERSISTENT_VIOLATIONS].details["corrections_total"] == 1
        assert len(second.incident_identities[sig.SIGNAL_PERSISTENT_VIOLATIONS]) == 1
        assert second.demotion_applied is False
        second_notifier.dispatch_event.assert_not_awaited()
        async with maker() as session:
            pipeline = await _pipeline_row(session)
            assert pipeline.earned_autonomy_level == "notify_on_complete"
            assert len(await _demotion_events(session)) == 1

    @pytest.mark.asyncio
    async def test_evasion_incident_attrition_does_not_double_demote(self, engine: AsyncEngine) -> None:
        now = datetime(2026, 6, 15, 12, 0, tzinfo=UTC)
        maker = async_sessionmaker(engine, expire_on_commit=False)
        async with maker() as session, session.begin():
            await _seed_org(session, autonomy_gating=True, policy_yaml=_POLICY_YAML)
            await _seed_pipeline(session, default="fully_autonomous", ceiling="fully_autonomous")
            older = await _add_run(
                session,
                run_number=1,
                created_at=now - timedelta(days=6, hours=12),
                guardrail_summary={"bound": 10, "errored": 0, "unexpected_skips": 1},
            )
            recent = await _add_run(
                session,
                run_number=2,
                created_at=now - timedelta(days=1),
                guardrail_summary={"bound": 10, "errored": 0, "unexpected_skips": 1},
            )

        first = await sig.run_autonomy_shadow_evaluation(lambda: maker(), org_id=_ORG, pipeline_id=_PIPELINE, now=now, notifier=AsyncMock())
        assert first is not None
        assert first.decision == sig.DECISION_DEMOTION
        assert first.triggering_signals == [sig.SIGNAL_EVASION_DRIFT]
        assert first.demotion_applied is True
        assert first.signals[sig.SIGNAL_EVASION_DRIFT].details["unexpected_skips"] == 2
        assert first.incident_identities[sig.SIGNAL_EVASION_DRIFT] == tuple(sorted((str(older), str(recent))))

        second_notifier = AsyncMock()
        second = await sig.run_autonomy_shadow_evaluation(lambda: maker(), org_id=_ORG, pipeline_id=_PIPELINE, now=now + timedelta(days=1), notifier=second_notifier)
        assert second is not None
        assert second.decision == sig.DECISION_DEMOTION
        assert second.triggering_signals == [sig.SIGNAL_EVASION_DRIFT]
        assert second.signals[sig.SIGNAL_EVASION_DRIFT].details["unexpected_skips"] == 1
        assert second.incident_identities[sig.SIGNAL_EVASION_DRIFT] == (str(recent),)
        assert second.demotion_applied is False
        second_notifier.dispatch_event.assert_not_awaited()
        async with maker() as session:
            pipeline = await _pipeline_row(session)
            assert pipeline.earned_autonomy_level == "notify_on_complete"
            assert len(await _demotion_events(session)) == 1

    @pytest.mark.asyncio
    async def test_multi_signal_evidence_retreat_keeps_remaining_signal_suppressed(self, engine: AsyncEngine) -> None:
        now = datetime(2026, 6, 15, 12, 0, tzinfo=UTC)
        maker = async_sessionmaker(engine, expire_on_commit=False)
        async with maker() as session, session.begin():
            await _seed_org(session, autonomy_gating=True, policy_yaml=_POLICY_YAML)
            await _seed_pipeline(session, default="fully_autonomous", ceiling="fully_autonomous")
            # Escapes stay in-window for both evaluations.
            escape_stamp = now - timedelta(days=1)
            escape_run = await _add_run(session, run_number=1, created_at=escape_stamp)
            await _add_gate_event(session, run_id=escape_run, gate_outcome="skipped", created_at=escape_stamp)
            await _add_feedback(session, run_id=escape_run, created_at=escape_stamp + timedelta(minutes=30))
            # Persistent evidence ages out entirely within a day.
            old_stamp = now - timedelta(days=6, hours=12)
            persistent_run = await _add_run(session, run_number=2, created_at=old_stamp)
            feedback = await _add_feedback(
                session,
                run_id=persistent_run,
                created_at=old_stamp,
                handler="ai_correction",
                status="escalated",
            )
            await _add_escalation(session, record_id=feedback, verdict="budget_exhausted", created_at=old_stamp)

        first = await sig.run_autonomy_shadow_evaluation(lambda: maker(), org_id=_ORG, pipeline_id=_PIPELINE, now=now, notifier=AsyncMock())
        assert first is not None
        assert first.decision == sig.DECISION_DEMOTION
        assert first.demotion_applied is True
        assert first.triggering_signals == [sig.SIGNAL_PERSISTENT_VIOLATIONS, sig.SIGNAL_ESCAPES]

        second_notifier = AsyncMock()
        second = await sig.run_autonomy_shadow_evaluation(lambda: maker(), org_id=_ORG, pipeline_id=_PIPELINE, now=now + timedelta(days=1), notifier=second_notifier)
        assert second is not None
        assert second.decision == sig.DECISION_DEMOTION
        assert second.triggering_signals == [sig.SIGNAL_ESCAPES]
        assert second.signals[sig.SIGNAL_PERSISTENT_VIOLATIONS].rule_fired is False
        assert second.demotion_applied is False
        second_notifier.dispatch_event.assert_not_awaited()
        async with maker() as session:
            pipeline = await _pipeline_row(session)
            assert pipeline.earned_autonomy_level == "notify_on_complete"
            events = await _demotion_events(session)
            assert len(events) == 1
            payload = events[0].payload_json
            covered = payload["covered_incident_identities"]
            assert len(covered) == 2
            assert f"{sig.SIGNAL_ESCAPES}:{escape_run}:feedback" in covered
            assert f"{sig.SIGNAL_PERSISTENT_VIOLATIONS}:{feedback}" in covered

    @pytest.mark.asyncio
    async def test_policy_hash_change_starts_fresh_covered_set_and_demotes_again(self, engine: AsyncEngine) -> None:
        now = datetime(2026, 6, 15, 12, 0, tzinfo=UTC)
        maker = async_sessionmaker(engine, expire_on_commit=False)
        async with maker() as session, session.begin():
            await _seed_org(session, autonomy_gating=True, policy_yaml=_POLICY_YAML)
            await _seed_pipeline(session, default="fully_autonomous", ceiling="fully_autonomous")
            await _seed_escape_evidence(session, now=now)
        first = await sig.run_autonomy_shadow_evaluation(lambda: maker(), org_id=_ORG, pipeline_id=_PIPELINE, now=now, notifier=AsyncMock())
        assert first is not None
        assert first.demotion_applied is True

        # Re-apply the SAME pin with a modified policy (different hash).
        changed_yaml = _POLICY_YAML.replace("cooldown_days: 3", "cooldown_days: 4")
        async with maker() as session, session.begin():
            org = (await session.execute(select(Organisation).where(Organisation.id == _ORG))).scalar_one()
            config_set = load_config_set(changed_yaml)
            pin = GuardrailPin(
                org_id=_ORG,
                applied_hash=hash_config_set(config_set),
                applied_at="2026-01-02T00:00:00+00:00",
                serialized_snapshot=changed_yaml,
                status="clean",
            )
            org.guardrail_pins_json = pin.to_json()
            await session.flush()

        second = await sig.run_autonomy_shadow_evaluation(lambda: maker(), org_id=_ORG, pipeline_id=_PIPELINE, now=now + timedelta(hours=1), notifier=AsyncMock())
        assert second is not None
        assert second.policy_hash != first.policy_hash
        assert second.decision == sig.DECISION_DEMOTION
        assert second.demotion_applied is True
        async with maker() as session:
            pipeline = await _pipeline_row(session)
            assert pipeline.earned_autonomy_level == "manual_approval"
            events = await _demotion_events(session)
            assert len(events) == 2
            newest = max(events, key=lambda event: event.created_at)
            payload = newest.payload_json
            assert payload["covered_incident_identities"] == payload["triggering_incident_identities"]

    @pytest.mark.asyncio
    async def test_covered_identities_fallback_to_triggering_when_legacy_payload_lacks_coverage(self, engine: AsyncEngine) -> None:
        now = datetime(2026, 6, 15, 12, 0, tzinfo=UTC)
        maker = async_sessionmaker(engine, expire_on_commit=False)
        async with maker() as session, session.begin():
            await _seed_org(session, autonomy_gating=True, policy_yaml=_POLICY_YAML)
            await _seed_pipeline(session, default="fully_autonomous", ceiling="fully_autonomous")
            stamp = now - timedelta(days=1)
            run_id = await _add_run(session, run_number=1, created_at=stamp)
            await _add_gate_event(session, run_id=run_id, gate_outcome="skipped", created_at=stamp)
            await _add_feedback(session, run_id=run_id, created_at=stamp + timedelta(minutes=30))
            # A pre-coverage automatic demotion payload: fingerprint +
            # triggering identities only, no covered_incident_identities.
            policy = load_config_set(_POLICY_YAML).autonomy_policy
            session.add(
                AuditEvent(
                    organisation_id=_ORG,
                    event_type=sig.AUTONOMY_DEMOTED,
                    resource_type="pipeline",
                    resource_id=_PIPELINE,
                    payload_json={
                        "decision": sig.DECISION_DEMOTION,
                        "policy_hash": hash_autonomy_policy(policy),
                        "evidence_fingerprint": "legacy-fingerprint",
                        "triggering_incident_identities": [f"{sig.SIGNAL_ESCAPES}:{run_id}:feedback"],
                    },
                    created_at=now - timedelta(minutes=10),
                )
            )
            await session.flush()

        report = await sig.run_autonomy_shadow_evaluation(lambda: maker(), org_id=_ORG, pipeline_id=_PIPELINE, now=now, notifier=AsyncMock())
        assert report is not None
        assert report.decision == sig.DECISION_DEMOTION
        assert report.demotion_applied is False
        async with maker() as session:
            pipeline = await _pipeline_row(session)
            assert pipeline.earned_autonomy_level is None
            assert len(await _demotion_events(session)) == 1

    @pytest.mark.asyncio
    async def test_automatic_demotion_payload_without_coverage_or_policy_hash_rearms(self, engine: AsyncEngine) -> None:
        now = datetime(2026, 6, 15, 12, 0, tzinfo=UTC)
        maker = async_sessionmaker(engine, expire_on_commit=False)
        async with maker() as session, session.begin():
            await _seed_org(session, autonomy_gating=True, policy_yaml=_POLICY_YAML)
            await _seed_pipeline(session, default="fully_autonomous", ceiling="fully_autonomous")
            stamp = now - timedelta(days=1)
            run_id = await _add_run(session, run_number=1, created_at=stamp)
            await _add_gate_event(session, run_id=run_id, gate_outcome="skipped", created_at=stamp)
            await _add_feedback(session, run_id=run_id, created_at=stamp + timedelta(minutes=30))
            session.add(
                AuditEvent(
                    organisation_id=_ORG,
                    event_type=sig.AUTONOMY_DEMOTED,
                    resource_type="pipeline",
                    resource_id=_PIPELINE,
                    payload_json={"evidence_fingerprint": "legacy-fingerprint"},
                    created_at=now - timedelta(minutes=10),
                )
            )
            await session.flush()

        report = await sig.run_autonomy_shadow_evaluation(lambda: maker(), org_id=_ORG, pipeline_id=_PIPELINE, now=now, notifier=AsyncMock())
        assert report is not None
        assert report.decision == sig.DECISION_DEMOTION
        assert report.demotion_applied is True
        async with maker() as session:
            pipeline = await _pipeline_row(session)
            assert pipeline.earned_autonomy_level == "notify_on_complete"
            events = await _demotion_events(session)
            assert len(events) == 2
            newest = max(events, key=lambda event: event.created_at)
            assert newest.payload_json["covered_incident_identities"] == newest.payload_json["triggering_incident_identities"]

    @pytest.mark.asyncio
    async def test_new_escape_category_on_same_run_changes_identity_and_demotes_again(self, engine: AsyncEngine) -> None:
        now = datetime(2026, 6, 15, 12, 0, tzinfo=UTC)
        maker = async_sessionmaker(engine, expire_on_commit=False)
        run_id = uuid.uuid4()
        async with maker() as session, session.begin():
            await _seed_org(session, autonomy_gating=True, policy_yaml=_POLICY_YAML)
            await _seed_pipeline(session, default="fully_autonomous", ceiling="fully_autonomous")
            session.add(
                Run(
                    id=run_id,
                    organisation_id=_ORG,
                    pipeline_id=_PIPELINE,
                    snapshot_id=uuid.uuid4(),
                    trigger_type="manual",
                    run_number=1,
                    input_hash="h" * 32,
                    langgraph_thread_id=f"thread-{run_id}",
                    created_at=now - timedelta(days=1),
                )
            )
            await session.flush()
            await _add_gate_event(session, run_id=run_id, gate_outcome="skipped", created_at=now - timedelta(days=1))
            await _add_feedback(session, run_id=run_id, created_at=now - timedelta(days=1) + timedelta(minutes=30))

        first = await sig.run_autonomy_shadow_evaluation(lambda: maker(), org_id=_ORG, pipeline_id=_PIPELINE, now=now, notifier=AsyncMock())
        assert first is not None
        assert first.demotion_applied is True
        assert first.incident_identities[sig.SIGNAL_ESCAPES] == (f"{run_id}:feedback",)

        async with maker() as session, session.begin():
            session.add(
                PolicyGateDecision(
                    id=uuid.uuid4(),
                    organisation_id=_ORG,
                    policy_gate_id=uuid.uuid4(),
                    check_id=uuid.uuid4(),
                    resolved_action="block",
                    run_id=run_id,
                    created_at=now + timedelta(minutes=1),
                )
            )
            await session.flush()

        second = await sig.run_autonomy_shadow_evaluation(lambda: maker(), org_id=_ORG, pipeline_id=_PIPELINE, now=now + timedelta(hours=1), notifier=AsyncMock())
        assert second is not None
        assert second.decision == sig.DECISION_DEMOTION
        assert second.demotion_applied is True
        assert second.incident_identities[sig.SIGNAL_ESCAPES] == (f"{run_id}:feedback", f"{run_id}:policy_block")
        assert sig._evidence_fingerprint(second) != sig._evidence_fingerprint(first)
        async with maker() as session:
            pipeline = await _pipeline_row(session)
            assert pipeline.earned_autonomy_level == "manual_approval"
            assert len(await _demotion_events(session)) == 2

    @pytest.mark.asyncio
    async def test_manual_demotion_event_without_fingerprint_does_not_mask_guard(self, engine: AsyncEngine) -> None:
        now = datetime(2026, 6, 15, 12, 0, tzinfo=UTC)
        maker = async_sessionmaker(engine, expire_on_commit=False)
        async with maker() as session, session.begin():
            await _seed_org(session, autonomy_gating=True, policy_yaml=_POLICY_YAML)
            await _seed_pipeline(session, default="fully_autonomous", ceiling="fully_autonomous")
            await _seed_escape_evidence(session, now=now)
        first = await sig.run_autonomy_shadow_evaluation(lambda: maker(), org_id=_ORG, pipeline_id=_PIPELINE, now=now, notifier=AsyncMock())
        assert first is not None
        assert first.demotion_applied is True
        # A manual demotion event (no evidence fingerprint) lands afterwards;
        # the automatic same-evidence guard must still find the prior automatic
        # event and refuse to demote again.
        async with maker() as session, session.begin():
            session.add(
                AuditEvent(
                    organisation_id=_ORG,
                    event_type=sig.AUTONOMY_DEMOTED,
                    resource_type="pipeline",
                    resource_id=_PIPELINE,
                    payload_json={"previous_level": "notify_on_complete", "new_level": "manual_approval", "reason": "manual"},
                    created_at=now + timedelta(minutes=5),
                )
            )
            await session.flush()
        second = await sig.run_autonomy_shadow_evaluation(lambda: maker(), org_id=_ORG, pipeline_id=_PIPELINE, now=now + timedelta(hours=1), notifier=AsyncMock())
        assert second is not None
        assert second.demotion_applied is False
        async with maker() as session:
            pipeline = await _pipeline_row(session)
            assert pipeline.earned_autonomy_level == "notify_on_complete"
            assert len(await _demotion_events(session)) == 2

    @pytest.mark.asyncio
    async def test_promotion_stays_shadow_only_when_flag_on(self, engine: AsyncEngine) -> None:
        now = datetime(2026, 6, 15, 12, 0, tzinfo=UTC)
        maker = async_sessionmaker(engine, expire_on_commit=False)
        async with maker() as session, session.begin():
            await _seed_org(session, autonomy_gating=True, policy_yaml=_POLICY_YAML)
            await _seed_pipeline(session, default="manual_approval", ceiling="fully_autonomous")
            run_id = uuid.uuid4()
            session.add(
                AuditEvent(
                    organisation_id=_ORG,
                    event_type=sig.AUTONOMY_LEVEL_APPLIED,
                    resource_type="run",
                    resource_id=run_id,
                    payload_json={"gate_outcome": "fired", "review_id": "approved-gate"},
                    created_at=now - timedelta(days=1),
                )
            )
            session.add(
                HitlClaim(
                    organisation_id=_ORG,
                    run_id=run_id,
                    pipeline_id=_PIPELINE,
                    review_id="approved-gate",
                    decision="approved",
                    decided_by=_ACCOUNT,
                    expires_at=now,
                )
            )
            await session.flush()
        notifier = AsyncMock()
        report = await sig.run_autonomy_shadow_evaluation(lambda: maker(), org_id=_ORG, pipeline_id=_PIPELINE, now=now, notifier=notifier)

        assert report is not None
        assert report.decision == sig.DECISION_PROMOTION
        assert report.demotion_applied is False
        notifier.dispatch_event.assert_not_awaited()
        async with maker() as session:
            pipeline = await _pipeline_row(session)
            assert pipeline.earned_autonomy_level is None
            assert not await _demotion_events(session)
            shadow_events = await _shadow_events(session)
            assert len(shadow_events) == 1
            assert shadow_events[0].event_type == sig.AUTONOMY_PROMOTION_SHADOWED
            assert shadow_events[0].payload_json["mode"] == sig.MODE_SHADOW

    @pytest.mark.asyncio
    async def test_notification_failure_is_logged_and_never_rolls_back_demotion(self, engine: AsyncEngine, caplog: pytest.LogCaptureFixture) -> None:
        now = datetime(2026, 6, 15, 12, 0, tzinfo=UTC)
        maker = async_sessionmaker(engine, expire_on_commit=False)
        async with maker() as session, session.begin():
            await _seed_org(session, autonomy_gating=True, policy_yaml=_POLICY_YAML)
            await _seed_pipeline(session, default="fully_autonomous", ceiling="fully_autonomous")
            await _seed_escape_evidence(session, now=now)
        notifier = AsyncMock()
        notifier.dispatch_event.side_effect = RuntimeError("notify boom")
        with caplog.at_level("ERROR", logger="farna.core.run_context.autonomy_signals"):
            report = await sig.run_autonomy_shadow_evaluation(lambda: maker(), org_id=_ORG, pipeline_id=_PIPELINE, now=now, notifier=notifier)

        assert report is not None
        assert report.demotion_applied is True
        assert "autonomy_signals.notification_failed" in caplog.text
        async with maker() as session:
            pipeline = await _pipeline_row(session)
            assert pipeline.earned_autonomy_level == "notify_on_complete"
            assert len(await _demotion_events(session)) == 1

    @pytest.mark.asyncio
    async def test_notification_without_owner_team_is_org_wide(self, engine: AsyncEngine) -> None:
        now = datetime(2026, 6, 15, 12, 0, tzinfo=UTC)
        maker = async_sessionmaker(engine, expire_on_commit=False)
        async with maker() as session, session.begin():
            await _seed_org(session, autonomy_gating=True, policy_yaml=_POLICY_YAML)
            await _seed_pipeline(session, default="fully_autonomous", ceiling="fully_autonomous", owner_team_id=None)
            await _seed_escape_evidence(session, now=now)
        notifier = AsyncMock()
        report = await sig.run_autonomy_shadow_evaluation(lambda: maker(), org_id=_ORG, pipeline_id=_PIPELINE, now=now, notifier=notifier)
        assert report is not None
        assert report.demotion_applied is True
        notifier.dispatch_event.assert_awaited_once()
        assert notifier.dispatch_event.await_args.kwargs["team_id"] is None
        assert notifier.dispatch_event.await_args.kwargs["target_user_id"] is None

    @pytest.mark.asyncio
    async def test_notification_timeout_is_logged_and_swallowed(self, engine: AsyncEngine, caplog: pytest.LogCaptureFixture) -> None:
        now = datetime(2026, 6, 15, 12, 0, tzinfo=UTC)
        maker = async_sessionmaker(engine, expire_on_commit=False)
        async with maker() as session, session.begin():
            await _seed_org(session, autonomy_gating=True, policy_yaml=_POLICY_YAML)
            await _seed_pipeline(session, default="fully_autonomous", ceiling="fully_autonomous")
            await _seed_escape_evidence(session, now=now)
        notifier = AsyncMock()
        notifier.dispatch_event.side_effect = TimeoutError
        with caplog.at_level("WARNING", logger="farna.core.run_context.autonomy_signals"):
            report = await sig.run_autonomy_shadow_evaluation(lambda: maker(), org_id=_ORG, pipeline_id=_PIPELINE, now=now, notifier=notifier)
        assert report is not None
        assert report.demotion_applied is True
        assert "autonomy_signals.notification_timeout" in caplog.text

    @pytest.mark.asyncio
    async def test_default_notifier_builder_is_used_and_init_failure_is_swallowed(self, engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
        now = datetime(2026, 6, 15, 12, 0, tzinfo=UTC)
        maker = async_sessionmaker(engine, expire_on_commit=False)
        async with maker() as session, session.begin():
            await _seed_org(session, autonomy_gating=True, policy_yaml=_POLICY_YAML)
            await _seed_pipeline(session, default="fully_autonomous", ceiling="fully_autonomous")
            await _seed_escape_evidence(session, now=now)
        built = AsyncMock()
        monkeypatch.setattr("farna.core.alert_dispatch.build_notifier", lambda _settings: built)
        first = await sig.run_autonomy_shadow_evaluation(lambda: maker(), org_id=_ORG, pipeline_id=_PIPELINE, now=now)
        assert first is not None
        assert first.demotion_applied is True
        built.dispatch_event.assert_awaited_once()

        # New evidence so the next evaluation genuinely demotes again and
        # reaches the notifier builder.
        async with maker() as session, session.begin():
            await _seed_escape_evidence(session, now=now, run_number=2, created_at=now + timedelta(minutes=30))

        def _explode(_settings: Any) -> Any:
            raise RuntimeError("notifier init boom")

        monkeypatch.setattr("farna.core.alert_dispatch.build_notifier", _explode)
        with caplog.at_level("ERROR", logger="farna.core.run_context.autonomy_signals"):
            second = await sig.run_autonomy_shadow_evaluation(lambda: maker(), org_id=_ORG, pipeline_id=_PIPELINE, now=now + timedelta(hours=1))
        assert second is not None
        assert second.demotion_applied is True
        assert "autonomy_signals.notification_init_failed" in caplog.text

    @pytest.mark.asyncio
    async def test_notification_builder_cancellation_propagates(self, monkeypatch: pytest.MonkeyPatch) -> None:
        signals, decision, triggering = sig.evaluate_signal_rules(sig.SignalCounts(corrections_total=8, budget_exhausted=8), _policy())
        report = _report(decision, signals, triggering)

        def _cancelled(_settings: Any) -> Any:
            raise asyncio.CancelledError

        monkeypatch.setattr("farna.core.alert_dispatch.build_notifier", _cancelled)
        with pytest.raises(asyncio.CancelledError):
            await sig._notify_autonomy_demoted(report, org_id=_ORG, notifier=None)

    @pytest.mark.asyncio
    async def test_notification_dispatch_cancellation_propagates(self) -> None:
        signals, decision, triggering = sig.evaluate_signal_rules(sig.SignalCounts(corrections_total=8, budget_exhausted=8), _policy())
        report = _report(decision, signals, triggering)
        notifier = AsyncMock()
        notifier.dispatch_event.side_effect = asyncio.CancelledError

        with pytest.raises(asyncio.CancelledError):
            await sig._notify_autonomy_demoted(report, org_id=_ORG, notifier=notifier)

    @pytest.mark.asyncio
    async def test_demotion_write_returning_none_returns_none(self, engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch) -> None:
        now = datetime(2026, 6, 15, 12, 0, tzinfo=UTC)
        maker = async_sessionmaker(engine, expire_on_commit=False)
        async with maker() as session, session.begin():
            await _seed_org(session, autonomy_gating=True, policy_yaml=_POLICY_YAML)
            await _seed_pipeline(session, default="fully_autonomous", ceiling="fully_autonomous")
            await _seed_escape_evidence(session, now=now)
        monkeypatch.setattr(
            "farna.db.crud.pipeline.set_earned_autonomy_level",
            AsyncMock(return_value=None),
        )
        notifier = AsyncMock()
        report = await sig.run_autonomy_shadow_evaluation(lambda: maker(), org_id=_ORG, pipeline_id=_PIPELINE, now=now, notifier=notifier)
        assert report is None
        notifier.dispatch_event.assert_not_awaited()


class TestSweep:
    @pytest.mark.asyncio
    async def test_sweep_lists_active_org_pipelines_and_counts_decisions(self, engine: AsyncEngine) -> None:
        other_org = uuid.uuid4()
        other_pipeline = uuid.uuid4()
        suspended_org = uuid.uuid4()
        suspended_pipeline = uuid.uuid4()
        maker = async_sessionmaker(engine, expire_on_commit=False)
        async with maker() as session, session.begin():
            await _seed_org(session, autonomy_gating=True, policy_yaml=_POLICY_YAML)
            await _seed_pipeline(session)
            session.add(Organisation(id=other_org, name="other", slug="other", settings_json={}, otel_config_json={}))
            session.add(Pipeline(id=other_pipeline, organisation_id=other_org, name="p2", account_id=_ACCOUNT, workspace_id=uuid.uuid4()))
            session.add(Organisation(id=suspended_org, name="suspended", slug="suspended", status="suspended", settings_json={}, otel_config_json={}))
            session.add(Pipeline(id=suspended_pipeline, organisation_id=suspended_org, name="p3", account_id=_ACCOUNT, workspace_id=uuid.uuid4()))
            await session.flush()

        outcomes: dict[uuid.UUID, Any] = {
            _PIPELINE: SimpleNamespace(decision=sig.DECISION_DEMOTION),
            other_pipeline: SimpleNamespace(decision=sig.DECISION_INSUFFICIENT),
        }

        async def _evaluator(_factory: Any, *, org_id: uuid.UUID, pipeline_id: uuid.UUID, now: datetime | None = None) -> Any:
            del org_id, now
            return outcomes[pipeline_id]

        stats = await sig.sweep_autonomy_shadow_evaluations(lambda: maker(), evaluator=_evaluator)
        assert stats["pipelines"] == 2
        assert stats["demotion_shadowed"] == 1
        assert stats["insufficient_evidence"] == 1
        assert stats["errors"] == 0
        assert stats["skipped"] == 0

    @pytest.mark.asyncio
    async def test_sweep_counts_promotion_no_action_skipped_and_errors(self, engine: AsyncEngine) -> None:
        pipeline_ids = [uuid.uuid4() for _ in range(4)]
        maker = async_sessionmaker(engine, expire_on_commit=False)
        async with maker() as session, session.begin():
            await _seed_org(session)
            for index, pipeline_id in enumerate(pipeline_ids):
                session.add(Pipeline(id=pipeline_id, organisation_id=_ORG, name=f"p{index}", account_id=_ACCOUNT, workspace_id=uuid.uuid4()))
            await session.flush()

        calls: dict[uuid.UUID, Any] = {
            pipeline_ids[0]: SimpleNamespace(decision=sig.DECISION_PROMOTION),
            pipeline_ids[1]: SimpleNamespace(decision=sig.DECISION_NO_ACTION),
            pipeline_ids[2]: None,
        }

        async def _evaluator(_factory: Any, *, org_id: uuid.UUID, pipeline_id: uuid.UUID, now: datetime | None = None) -> Any:
            del org_id, now
            if pipeline_id == pipeline_ids[3]:
                raise RuntimeError("boom")
            return calls[pipeline_id]

        stats = await sig.sweep_autonomy_shadow_evaluations(lambda: maker(), evaluator=_evaluator)
        assert stats["pipelines"] == 4
        assert stats["promotion_shadowed"] == 1
        assert stats["no_action"] == 1
        assert stats["skipped"] == 1
        assert stats["errors"] == 1

    @pytest.mark.asyncio
    async def test_sweep_counts_enforced_demotion_and_passes_notifier(self, engine: AsyncEngine) -> None:
        pipeline_ids = [uuid.uuid4() for _ in range(3)]
        maker = async_sessionmaker(engine, expire_on_commit=False)
        async with maker() as session, session.begin():
            await _seed_org(session)
            for index, pipeline_id in enumerate(pipeline_ids):
                session.add(Pipeline(id=pipeline_id, organisation_id=_ORG, name=f"p{index}", account_id=_ACCOUNT))
            await session.flush()

        reports: dict[uuid.UUID, Any] = {
            pipeline_ids[0]: SimpleNamespace(decision=sig.DECISION_DEMOTION, mode=sig.MODE_ENFORCED, demotion_applied=True),
            pipeline_ids[1]: SimpleNamespace(decision=sig.DECISION_DEMOTION, mode=sig.MODE_ENFORCED, demotion_applied=False),
            pipeline_ids[2]: SimpleNamespace(decision=sig.DECISION_DEMOTION, mode=sig.MODE_SHADOW, demotion_applied=False),
        }
        seen: list[Any] = []

        async def _evaluator(_factory: Any, *, org_id: uuid.UUID, pipeline_id: uuid.UUID, now: datetime | None = None, notifier: Any = None) -> Any:
            del org_id, now
            seen.append(notifier)
            return reports[pipeline_id]

        notifier = object()
        stats = await sig.sweep_autonomy_shadow_evaluations(lambda: maker(), evaluator=_evaluator, notifier=notifier)
        assert stats["demoted"] == 1
        assert stats["demotion_skipped"] == 1
        assert stats["demotion_shadowed"] == 1
        assert seen == [notifier, notifier, notifier]

    @pytest.mark.asyncio
    async def test_sweep_propagates_cancellation(self, engine: AsyncEngine) -> None:
        maker = async_sessionmaker(engine, expire_on_commit=False)
        async with maker() as session, session.begin():
            await _seed_org(session)
            await _seed_pipeline(session)

        async def _cancelled(_factory: Any, *, org_id: uuid.UUID, pipeline_id: uuid.UUID, now: datetime | None = None) -> Any:
            del org_id, pipeline_id, now
            raise asyncio.CancelledError

        with pytest.raises(asyncio.CancelledError):
            await sig.sweep_autonomy_shadow_evaluations(lambda: maker(), evaluator=_cancelled)


def test_shadow_evaluator_below_sample_minimum_and_no_raw_pass_rate() -> None:
    signals = _rules(sig.SignalCounts(corrections_total=1, budget_exhausted=1, evasion_guarded_runs=1))
    persistent = signals[sig.SIGNAL_PERSISTENT_VIOLATIONS]
    assert persistent.sufficient_evidence is False
    assert persistent.rule_fired is False
    for signal in signals.values():
        assert "pass_rate" not in signal.details
        assert "pass_rate" not in signal.to_dict()


def test_primary_sample_size_falls_back_when_triggering_signal_missing() -> None:
    signals, _decision, _triggering = sig.evaluate_signal_rules(sig.SignalCounts(corrections_total=8), _policy())
    report = _report(sig.DECISION_DEMOTION, signals, ["missing_signal"])
    assert report.primary_sample_size() == 8
    empty = _report(sig.DECISION_INSUFFICIENT, {}, [])
    assert empty.primary_sample_size() == 0


def test_autonomy_level_handles_empty_and_non_string_raw() -> None:
    assert sig._autonomy_level("", "default") is sig.AutonomyLevel.MANUAL_APPROVAL
    assert sig._autonomy_level(123, "default") is sig.AutonomyLevel.MANUAL_APPROVAL
    assert sig._autonomy_level("fully_autonomous", "earned") is sig.AutonomyLevel.FULLY_AUTONOMOUS


@pytest.mark.asyncio
async def test_shadow_evaluation_cancellation_propagates() -> None:
    def _cancelled_factory() -> Any:
        raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await sig.run_autonomy_shadow_evaluation(_cancelled_factory, org_id=_ORG, pipeline_id=_PIPELINE)


@pytest.mark.asyncio
async def test_saq_autonomy_shadow_sweep_wrapper(monkeypatch: pytest.MonkeyPatch) -> None:
    from farna.core import saq_worker
    from farna.core.run_context import autonomy_signals

    captured: list[Any] = []

    async def _sweep(factory: Any) -> dict[str, Any]:
        captured.append(factory)
        return {"pipelines": 2, "demotion_shadowed": 1}

    monkeypatch.setattr(saq_worker, "_make_system_session_factory", lambda: "SYSTEM_FACTORY")
    monkeypatch.setattr(autonomy_signals, "sweep_autonomy_shadow_evaluations", _sweep)
    stats = await saq_worker.autonomy_shadow_sweep({})
    assert stats == {"pipelines": 2, "demotion_shadowed": 1}
    assert captured == ["SYSTEM_FACTORY"]
