"""Typed-judge cascade, cost estimation and question-set hash (ADR 066 D7/D14/D15/D18)."""

from __future__ import annotations

import asyncio
import json
import uuid
from types import SimpleNamespace
from typing import Any

import pytest

from farna.core.check_engine import CheckDefinition, CheckType
from farna.core.check_engine import typed_judge as typed_judge_pkg
from farna.core.check_engine.typed_judge import (
    CostBasis,
    JudgeConfidenceKind,
    JudgeErrorCode,
    JudgeExecutionError,
    JudgeIdentity,
    JudgeOutcome,
    JudgeVerdict,
)
from farna.core.check_engine.typed_judge.cascade import (
    NOMINAL_RUNG_COST_USD,
    cascade_reservation_units,
    cascade_settings,
    question_set_hash,
    question_set_hash_from_parts,
    reset_escalation_reserver,
    run_typed_cascade,
    set_escalation_reserver,
    should_escalate,
    stamp_verdict_cost,
)
from farna.core.pipeline_engine import llm_judge

_VENDOR = JudgeIdentity(mechanism="decision_model", judge_backend_id="dm-1", vendor="jev")
_MODEL = JudgeIdentity(mechanism="model_backend", judge_backend_id="mb-1")


def _verdict(
    *,
    outcome: JudgeOutcome = JudgeOutcome.PASS,
    confidence: float | None = 0.5,
    kind: JudgeConfidenceKind = JudgeConfidenceKind.VENDOR_CLAIMED_CALIBRATED,
    judge: JudgeIdentity = _VENDOR,
    usage: dict[str, Any] | None = None,
    score: float | None = 0.5,
    vetoed: bool = False,
) -> JudgeVerdict:
    return JudgeVerdict(
        outcome=outcome,
        score=score,
        confidence=confidence,
        confidence_kind=kind,
        judge=judge,
        usage=usage,
        vetoed=vetoed,
    )


def _config(
    *,
    enabled: bool | None = True,
    threshold: float = 0.9,
    backend_id: str = "11111111-1111-1111-1111-111111111111",
    backing_kind: str = "decision_model",
) -> dict[str, Any]:
    cascade: dict[str, Any] = {
        "on": "derived_pass_confidence",
        "threshold": threshold,
        "escalate_to": {"kind": "model_backend", "model_backend_id": backend_id},
    }
    if enabled is not None:
        cascade["enabled"] = enabled
    backing: dict[str, Any] = {"kind": "decision_model", "vendor": "jev", "allow_hosted_egress": True} if backing_kind == "decision_model" else {"kind": "model_backend", "model_backend_id": backend_id}
    return {
        "answer_contract": "typed_questions",
        "field": "output",
        "backing": backing,
        "questions": [{"id": "q", "type": "noul", "weight": 1.0}],
        "pass_rule": {"kind": "weighted_score_at_least", "threshold": 0.5},
        "verdict_kind": "assessment",
        "cascade": cascade,
    }


class TestCascadeSettings:
    def test_vendor_primary_defaults_on_when_enabled_omitted(self) -> None:
        settings = cascade_settings(
            _config(enabled=None),
            JudgeConfidenceKind.VENDOR_CLAIMED_CALIBRATED,
        )
        assert settings is not None
        assert settings.threshold == pytest.approx(0.9)
        assert settings.escalate_to_backend_id == "11111111-1111-1111-1111-111111111111"

    def test_model_self_reported_is_opt_in_only(self) -> None:
        assert cascade_settings(_config(enabled=None, backing_kind="model_backend"), JudgeConfidenceKind.MODEL_SELF_REPORTED) is None
        enabled = cascade_settings(_config(enabled=True, backing_kind="model_backend"), JudgeConfidenceKind.MODEL_SELF_REPORTED)
        assert enabled is not None

    def test_explicit_false_disables_vendor_cascade(self) -> None:
        assert cascade_settings(_config(enabled=False), JudgeConfidenceKind.VENDOR_CLAIMED_CALIBRATED) is None

    def test_missing_cascade_is_none(self) -> None:
        config = _config()
        config.pop("cascade")
        assert cascade_settings(config, JudgeConfidenceKind.VENDOR_CLAIMED_CALIBRATED) is None

    @pytest.mark.parametrize("threshold", [True, "0.9", float("nan"), 1.2, -0.1])
    def test_invalid_threshold_is_configuration_error(self, threshold: Any) -> None:
        with pytest.raises(JudgeExecutionError) as exc:
            cascade_settings(_config(enabled=True, threshold=threshold), JudgeConfidenceKind.VENDOR_CLAIMED_CALIBRATED)
        assert exc.value.code is JudgeErrorCode.JUDGE_CONFIGURATION

    def test_missing_escalation_backend_is_configuration_error(self) -> None:
        config = _config(enabled=True)
        config["cascade"]["escalate_to"] = {"kind": "model_backend", "model_backend_id": ""}
        with pytest.raises(JudgeExecutionError) as exc:
            cascade_settings(config, JudgeConfidenceKind.VENDOR_CLAIMED_CALIBRATED)
        assert exc.value.code is JudgeErrorCode.JUDGE_CONFIGURATION

    def test_wrong_escalation_kind_is_configuration_error(self) -> None:
        config = _config(enabled=True)
        config["cascade"]["escalate_to"] = {"kind": "decision_model"}
        with pytest.raises(JudgeExecutionError):
            cascade_settings(config, JudgeConfidenceKind.VENDOR_CLAIMED_CALIBRATED)

    def test_reservation_units_only_for_enabled_cascade(self) -> None:
        assert cascade_reservation_units(_config(enabled=True)) == 1
        assert cascade_reservation_units(_config(enabled=None)) == 1
        assert cascade_reservation_units(_config(enabled=None, backing_kind="model_backend")) == 0
        assert cascade_reservation_units(_config(enabled=True, backend_id="")) == 0
        assert cascade_reservation_units({"cascade": None}) == 0


class TestShouldEscalate:
    def test_thresholds_on_derived_confidence_below_cut(self) -> None:
        assert should_escalate(_verdict(confidence=0.89), 0.9)
        assert not should_escalate(_verdict(confidence=0.9), 0.9)
        assert not should_escalate(_verdict(confidence=None), 0.9)

    def test_error_or_missing_confidence_never_escalates(self) -> None:
        error = JudgeVerdict(
            outcome=JudgeOutcome.ERROR,
            score=None,
            error_code=JudgeErrorCode.JUDGE_TIMEOUT,
            confidence=0.1,
        )
        assert not should_escalate(error, 0.9)
        assert not should_escalate(_verdict(confidence=None), 0.9)


class TestCostEstimation:
    def test_absent_usage_is_unpriced_and_never_zero(self) -> None:
        stamped = stamp_verdict_cost(_verdict(usage=None))
        assert stamped.cost_basis is CostBasis.UNPRICED
        assert stamped.estimated_cost_usd is None

    def test_decision_model_usage_is_vendor_reported(self) -> None:
        stamped = stamp_verdict_cost(_verdict(usage={"total_tokens": 10}))
        assert stamped.cost_basis is CostBasis.VENDOR_REPORTED
        assert stamped.estimated_cost_usd == pytest.approx(float(NOMINAL_RUNG_COST_USD))

    def test_model_backend_usage_is_provider_reported(self) -> None:
        stamped = stamp_verdict_cost(_verdict(judge=_MODEL, usage={"total_tokens": 10}))
        assert stamped.cost_basis is CostBasis.PROVIDER_REPORTED


class TestQuestionSetHash:
    def test_hash_is_stable_and_changes_with_questions_rule_or_kind(self) -> None:
        config = _config()
        baseline = question_set_hash(config)
        assert baseline == question_set_hash(dict(reversed(list(config.items()))))
        changed_question = _config()
        changed_question["questions"] = [{"id": "q", "type": "noul", "weight": 2.0}]
        changed_rule = _config()
        changed_rule["pass_rule"] = {"kind": "weighted_score_at_least", "threshold": 0.6}
        changed_kind = _config()
        changed_kind["verdict_kind"] = "derivation"
        assert len({baseline, question_set_hash(changed_question), question_set_hash(changed_rule), question_set_hash(changed_kind)}) == 4
        assert question_set_hash_from_parts(config["questions"], config["pass_rule"]) == baseline


class TestRunTypedCascade:
    def test_no_escalation_above_threshold_preserves_primary(self) -> None:
        primary = _verdict(confidence=0.95, kind=JudgeConfidenceKind.VENDOR_CLAIMED_CALIBRATED, usage={"total_tokens": 3})

        async def _primary() -> JudgeVerdict:
            return primary

        async def _escalate() -> JudgeVerdict:
            raise AssertionError("escalation must not run at or above the threshold")

        result = asyncio.run(run_typed_cascade(_config(enabled=True), primary_kind=JudgeConfidenceKind.VENDOR_CLAIMED_CALIBRATED, primary=_primary, escalation=_escalate))
        assert result.outcome is JudgeOutcome.PASS
        assert result.escalated is False
        assert not result.rungs
        assert result.confidence_kind is JudgeConfidenceKind.VENDOR_CLAIMED_CALIBRATED
        assert result.cost_basis is CostBasis.VENDOR_REPORTED
        assert result.question_set_hash == question_set_hash(_config(enabled=True))
        assert result.estimated_cost_usd == pytest.approx(float(NOMINAL_RUNG_COST_USD))

    def test_low_derived_confidence_escalates_and_returns_one_verdict_with_rungs(self) -> None:
        primary = _verdict(
            outcome=JudgeOutcome.FAIL,
            confidence=0.4,
            score=0.4,
            kind=JudgeConfidenceKind.VENDOR_CLAIMED_CALIBRATED,
            usage={"total_tokens": 10},
        )
        escalated = _verdict(
            outcome=JudgeOutcome.PASS,
            confidence=0.95,
            score=0.95,
            kind=JudgeConfidenceKind.MODEL_SELF_REPORTED,
            judge=_MODEL,
            usage={"total_tokens": 20},
        )
        reservations: list[str] = []

        async def _reserve() -> None:
            reservations.append("reserved")

        async def _primary() -> JudgeVerdict:
            return primary

        async def _escalate() -> JudgeVerdict:
            reservations.append("escalated")
            return escalated

        async def _run() -> JudgeVerdict:
            token = set_escalation_reserver(_reserve)
            try:
                return await run_typed_cascade(
                    _config(enabled=True),
                    primary_kind=JudgeConfidenceKind.VENDOR_CLAIMED_CALIBRATED,
                    primary=_primary,
                    escalation=_escalate,
                )
            finally:
                reset_escalation_reserver(token)

        result = asyncio.run(_run())
        assert result.outcome is JudgeOutcome.PASS
        assert result.escalated is True
        assert result.confidence_kind is JudgeConfidenceKind.MODEL_SELF_REPORTED
        assert result.confidence == pytest.approx(0.95)
        assert result.judge == _MODEL
        assert reservations == ["reserved", "escalated"]
        assert len(result.rungs) == 2
        assert result.rungs[0].rung == 0
        assert result.rungs[0].outcome is JudgeOutcome.FAIL
        assert result.rungs[0].cost_basis is CostBasis.VENDOR_REPORTED
        assert result.rungs[0].latency_ms is not None
        assert result.rungs[1].rung == 1
        assert result.rungs[1].outcome is JudgeOutcome.PASS
        assert result.rungs[1].cost_basis is CostBasis.PROVIDER_REPORTED
        assert result.cost_basis is CostBasis.PROVIDER_REPORTED
        assert result.estimated_cost_usd == pytest.approx(float(NOMINAL_RUNG_COST_USD) * 2)

    def test_failed_escalation_is_error_not_a_fallback_to_primary(self) -> None:
        primary = _verdict(confidence=0.3, outcome=JudgeOutcome.FAIL, score=0.3)

        async def _primary() -> JudgeVerdict:
            return primary

        async def _escalate() -> JudgeVerdict:
            raise JudgeExecutionError(JudgeErrorCode.PROVIDER_UNAVAILABLE, "escalation unavailable", judge=_MODEL)

        result = asyncio.run(
            run_typed_cascade(
                _config(enabled=True),
                primary_kind=JudgeConfidenceKind.VENDOR_CLAIMED_CALIBRATED,
                primary=_primary,
                escalation=_escalate,
            )
        )
        assert result.outcome is JudgeOutcome.ERROR
        assert result.error_code is JudgeErrorCode.PROVIDER_UNAVAILABLE
        assert result.score is None
        assert result.passed is False
        assert result.escalated is True
        assert [routcome.outcome for routcome in result.rungs] == [JudgeOutcome.FAIL, JudgeOutcome.ERROR]
        assert result.rungs[1].error_code is JudgeErrorCode.PROVIDER_UNAVAILABLE
        assert result.cost_basis is CostBasis.UNPRICED
        assert result.estimated_cost_usd is None

    def test_unexpected_escalation_exception_becomes_judge_unavailable_error(self) -> None:
        async def _primary() -> JudgeVerdict:
            return _verdict(confidence=0.1)

        async def _escalate() -> JudgeVerdict:
            raise RuntimeError("boom")

        result = asyncio.run(
            run_typed_cascade(
                _config(enabled=True),
                primary_kind=JudgeConfidenceKind.VENDOR_CLAIMED_CALIBRATED,
                primary=_primary,
                escalation=_escalate,
            )
        )
        assert result.outcome is JudgeOutcome.ERROR
        assert result.error_code is JudgeErrorCode.JUDGE_UNAVAILABLE
        assert "unexpectedly" in result.detail

    def test_gate_disabled_skips_escalation_even_when_low_confidence(self) -> None:
        async def _primary() -> JudgeVerdict:
            return _verdict(confidence=0.1)

        async def _escalate() -> JudgeVerdict:
            raise AssertionError("cascade disabled")

        result = asyncio.run(
            run_typed_cascade(
                _config(enabled=False),
                primary_kind=JudgeConfidenceKind.VENDOR_CLAIMED_CALIBRATED,
                primary=_primary,
                escalation=_escalate,
            )
        )
        assert result.outcome is JudgeOutcome.PASS
        assert result.escalated is False

    def test_unpriced_primary_makes_total_unavailable(self) -> None:
        async def _primary() -> JudgeVerdict:
            return _verdict(confidence=0.1, usage=None)

        async def _escalate() -> JudgeVerdict:
            return _verdict(confidence=0.9, judge=_MODEL, usage={"total_tokens": 1})

        result = asyncio.run(
            run_typed_cascade(
                _config(enabled=True),
                primary_kind=JudgeConfidenceKind.VENDOR_CLAIMED_CALIBRATED,
                primary=_primary,
                escalation=_escalate,
            )
        )
        assert result.cost_basis is CostBasis.UNPRICED
        assert result.estimated_cost_usd is None


class _TypedBackend:
    supports_native_structured_output = False

    def __init__(self, *, pass_probability: float, fail: bool = False) -> None:
        self.pass_probability = pass_probability
        self.fail = fail
        self.calls = 0

    async def invoke(self, messages: list[Any], output_schema: dict[str, Any] | None = None) -> Any:
        self.calls += 1
        if self.fail:
            raise RuntimeError("provider exploded")
        payload = {
            "answer": self.pass_probability >= 0.5,
            "probabilities": {"yes": self.pass_probability, "no": 1.0 - self.pass_probability},
            "detail": "reason",
        }
        return SimpleNamespace(
            content=json.dumps(payload),
            usage_metadata={"input_tokens": 2, "output_tokens": 3, "total_tokens": 5},
        )


class _Hub:
    def __init__(self, backends: dict[uuid.UUID, _TypedBackend]) -> None:
        self.backends = backends

    async def get(self, backend_id: uuid.UUID) -> _TypedBackend:
        return self.backends[backend_id]


def _check_def(primary_id: uuid.UUID, escalate_id: uuid.UUID, *, enabled: bool = True) -> CheckDefinition:
    return CheckDefinition(
        id=uuid.uuid4(),
        org_id=uuid.uuid4(),
        node_id="node-1",
        name="judge",
        check_type=CheckType.MODEL_JUDGE,
        config={
            "answer_contract": "typed_questions",
            "field": "output",
            "backing": {"kind": "model_backend", "model_backend_id": str(primary_id)},
            "questions": [{"id": "q", "type": "noul", "weight": 1.0}],
            "pass_rule": {"kind": "weighted_score_at_least", "threshold": 0.5},
            "cascade": {
                "enabled": enabled,
                "threshold": 0.9,
                "escalate_to": {"kind": "model_backend", "model_backend_id": str(escalate_id)},
            },
        },
        failure_behaviour="warn",
    )


class TestModelBackendCascadeWiring:
    def test_low_confidence_model_backend_verdict_escalates_on_the_same_hub(self) -> None:
        primary_id = uuid.uuid4()
        escalate_id = uuid.uuid4()
        primary_backend = _TypedBackend(pass_probability=0.4)
        escalate_backend = _TypedBackend(pass_probability=0.95)
        hub = _Hub({primary_id: primary_backend, escalate_id: escalate_backend})
        definition = _check_def(primary_id, escalate_id)

        verdict = asyncio.run(llm_judge._ajudge_typed_verdict(hub, primary_id, {"output": "value"}, definition))

        assert primary_backend.calls == 1
        assert escalate_backend.calls == 1
        assert verdict.escalated is True
        assert verdict.outcome is JudgeOutcome.PASS
        assert verdict.confidence == pytest.approx(0.95)
        assert verdict.confidence_kind is JudgeConfidenceKind.MODEL_SELF_REPORTED
        assert [rung.judge.judge_backend_id for rung in verdict.rungs] == [str(primary_id), str(escalate_id)]
        assert all(rung.cost_basis is CostBasis.PROVIDER_REPORTED for rung in verdict.rungs)
        assert verdict.estimated_cost_usd == pytest.approx(float(NOMINAL_RUNG_COST_USD) * 2)
        assert verdict.question_set_hash == question_set_hash(definition.config)

    def test_a_failed_escalation_backend_yields_error_not_primary_fallback(self) -> None:
        primary_id = uuid.uuid4()
        escalate_id = uuid.uuid4()
        hub = _Hub({primary_id: _TypedBackend(pass_probability=0.4), escalate_id: _TypedBackend(pass_probability=0.9, fail=True)})
        definition = _check_def(primary_id, escalate_id)

        verdict = asyncio.run(llm_judge._ajudge_typed_verdict(hub, primary_id, {"output": "value"}, definition))

        assert verdict.outcome is JudgeOutcome.ERROR
        assert verdict.error_code is JudgeErrorCode.JUDGE_UNAVAILABLE
        assert verdict.escalated is True
        assert verdict.score is None

    def test_allow_cascade_false_never_escalates(self) -> None:
        primary_id = uuid.uuid4()
        escalate_id = uuid.uuid4()
        primary_backend = _TypedBackend(pass_probability=0.1)
        escalate_backend = _TypedBackend(pass_probability=0.95)
        hub = _Hub({primary_id: primary_backend, escalate_id: escalate_backend})

        verdict = asyncio.run(llm_judge._ajudge_typed_verdict(hub, primary_id, {"output": "value"}, _check_def(primary_id, escalate_id), allow_cascade=False))

        assert verdict.escalated is False
        assert escalate_backend.calls == 0
        assert verdict.confidence_kind is JudgeConfidenceKind.MODEL_SELF_REPORTED

    def test_malformed_escalation_backend_id_is_configuration_error(self) -> None:
        primary_id = uuid.uuid4()
        definition = _check_def(primary_id, uuid.uuid4())
        definition.config["cascade"]["escalate_to"]["model_backend_id"] = "not-a-uuid"
        hub = _Hub({primary_id: _TypedBackend(pass_probability=0.1)})

        verdict = asyncio.run(llm_judge._ajudge_typed_verdict(hub, primary_id, {"output": "value"}, definition))

        assert verdict.outcome is JudgeOutcome.ERROR
        assert verdict.error_code is JudgeErrorCode.JUDGE_CONFIGURATION
        assert verdict.rungs[1].error_code is JudgeErrorCode.JUDGE_CONFIGURATION

    def test_exported_typed_judge_symbols_include_cascade_types(self) -> None:
        assert typed_judge_pkg.CostBasis is CostBasis
        assert typed_judge_pkg.CascadeRung is not None
