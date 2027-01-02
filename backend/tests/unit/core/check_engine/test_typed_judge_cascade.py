"""Typed-judge cascade, cost estimation and question-set hash (ADR 066 D7/D14/D15/D18)."""

from __future__ import annotations

import asyncio
import json
import uuid
from types import SimpleNamespace
from typing import Any

import pytest

from farna.core.check_engine import CheckDefinition, CheckEngine, CheckType, suite_run_judge
from farna.core.check_engine import typed_judge as typed_judge_pkg
from farna.core.check_engine import typed_judge_backends as backing_mod
from farna.core.check_engine.typed_judge import (
    CascadeRung,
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
    CascadeReservationRejectedError,
    _aggregate_cost,
    _run_escalation_rung,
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
from farna.core.check_engine.typed_judge.envelope import (
    _pass_confidence_from_distribution,
    _question_distribution,
)
from farna.core.model_backend_hub import BackendInitialisationError, BackendNotFoundError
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
        # Mixed cost provenance has no single truthful basis class.
        assert result.cost_basis is CostBasis.UNPRICED
        assert result.estimated_cost_usd is None

    def test_escalation_rung_keyboard_interrupt_propagates(self) -> None:
        async def _interrupt() -> JudgeVerdict:
            raise KeyboardInterrupt

        with pytest.raises(KeyboardInterrupt):
            asyncio.run(_run_escalation_rung(_interrupt))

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

    def test_escalation_reservation_rejection_propagates_from_llm_judge_path(self) -> None:
        primary_id = uuid.uuid4()
        escalate_id = uuid.uuid4()
        primary_backend = _TypedBackend(pass_probability=0.1)
        escalate_backend = _TypedBackend(pass_probability=0.95)
        hub = _Hub({primary_id: primary_backend, escalate_id: escalate_backend})

        def _reject() -> None:
            raise CascadeReservationRejectedError("over ceiling")

        token = set_escalation_reserver(_reject)
        try:
            with pytest.raises(CascadeReservationRejectedError):
                asyncio.run(llm_judge._ajudge_typed_verdict(hub, primary_id, {"output": "value"}, _check_def(primary_id, escalate_id)))
        finally:
            reset_escalation_reserver(token)

        assert escalate_backend.calls == 0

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


class TestCheckEngineReservationPropagation:
    def test_sync_engine_propagates_cascade_reservation_rejection(self) -> None:
        def _rejecting_judge(output: dict[str, Any], check_def: CheckDefinition) -> dict[str, Any]:
            raise CascadeReservationRejectedError("over ceiling")

        definition = CheckDefinition(
            id=uuid.uuid4(),
            org_id=uuid.uuid4(),
            name="judge",
            check_type=CheckType.MODEL_JUDGE,
            config=_config(enabled=True),
        )

        with pytest.raises(CascadeReservationRejectedError):
            CheckEngine().evaluate_result(
                {"output": "value"},
                definition,
                model_judge_callable=_rejecting_judge,
            )

    def test_async_engine_propagates_cascade_reservation_rejection(self) -> None:
        from farna.core.check_engine.execute_suite_run import CheckSuiteRunSpendExceededError

        class _RejectingAsyncJudge:
            async def ajudge(
                self,
                output: dict[str, Any],
                check_def: CheckDefinition,
            ) -> dict[str, Any]:
                raise CheckSuiteRunSpendExceededError("over ceiling")

        definition = CheckDefinition(
            id=uuid.uuid4(),
            org_id=uuid.uuid4(),
            name="judge",
            check_type=CheckType.MODEL_JUDGE,
            config=_config(enabled=True),
        )

        with pytest.raises(CheckSuiteRunSpendExceededError):
            asyncio.run(
                CheckEngine().evaluate_result_async(
                    {"output": "value"},
                    definition,
                    model_judge_callable=_RejectingAsyncJudge(),
                )
            )


class TestCheckEngineCascadeRoundTrip:
    def test_judge_dict_carries_cascade_fields_into_persisted_row(self) -> None:
        from decimal import Decimal

        from farna.core.check_engine import execute_suite_run as suite_mod

        verdict = JudgeVerdict(
            outcome=JudgeOutcome.PASS,
            score=0.95,
            confidence=0.95,
            confidence_kind=JudgeConfidenceKind.MODEL_SELF_REPORTED,
            escalated=True,
            cascade_heuristic=True,
            vetoed=False,
            usage={"input_tokens": 10, "output_tokens": 5},
            rungs=[
                CascadeRung(
                    rung=0,
                    outcome=JudgeOutcome.FAIL,
                    score=0.2,
                    confidence=0.2,
                    confidence_kind=JudgeConfidenceKind.MODEL_SELF_REPORTED,
                    usage={"input_tokens": 10, "output_tokens": 5},
                    cost_basis=CostBasis.PROVIDER_REPORTED,
                    estimated_cost_usd=0.001,
                ),
                CascadeRung(
                    rung=1,
                    outcome=JudgeOutcome.PASS,
                    score=0.95,
                    confidence=0.95,
                    confidence_kind=JudgeConfidenceKind.MODEL_SELF_REPORTED,
                    usage={"input_tokens": 12, "output_tokens": 6},
                    cost_basis=CostBasis.PROVIDER_REPORTED,
                    estimated_cost_usd=0.001,
                ),
            ],
            cost_basis=CostBasis.PROVIDER_REPORTED,
            estimated_cost_usd=0.002,
            question_set_hash="a" * 64,
        )
        definition = CheckDefinition(
            id=uuid.uuid4(),
            org_id=uuid.uuid4(),
            name="judge",
            check_type=CheckType.MODEL_JUDGE,
            config=_config(enabled=True),
        )

        result = CheckEngine().evaluate_result(
            {"output": "value"},
            definition,
            model_judge_callable=lambda _output, _check: verdict.to_json(),
        )

        assert result.judge_verdict is not None
        assert result.judge_verdict.cascade_heuristic is True
        assert result.judge_verdict.usage == {"input_tokens": 10, "output_tokens": 5}
        assert [rung.rung for rung in result.judge_verdict.rungs] == [0, 1]
        assert result.judge_verdict.cost_basis is CostBasis.PROVIDER_REPORTED
        assert result.judge_verdict.estimated_cost_usd == pytest.approx(0.002)
        assert result.judge_verdict.question_set_hash == "a" * 64

        row = suite_mod._case_result_row(
            SimpleNamespace(id=uuid.uuid4(), organisation_id=uuid.uuid4()),
            definition,
            result,
            check_definition_version=1,
        )
        assert row.question_set_hash == "a" * 64
        assert row.escalated is True
        assert row.cost_basis == "provider_reported"
        assert row.estimated_cost_usd == Decimal("0.002")
        assert row.judge_result_json is not None
        assert [rung["rung"] for rung in row.judge_result_json["rungs"]] == [0, 1]
        assert row.judge_result_json["cascade_heuristic"] is True
        assert row.judge_result_json["estimated_cost_usd"] == pytest.approx(0.002)
        assert row.judge_result_json["question_set_hash"] == "a" * 64
        assert row.judge_result_json["usage"] == {"input_tokens": 10, "output_tokens": 5}


class TestCascadeEdgeBranches:
    def test_aggregate_cost_of_no_rungs_is_unpriced(self) -> None:
        assert _aggregate_cost([]) == (CostBasis.UNPRICED, None)

    def test_aggregate_cost_of_mixed_provenance_is_unpriced(self) -> None:
        rungs = [
            CascadeRung(rung=0, outcome=JudgeOutcome.PASS, cost_basis=CostBasis.VENDOR_REPORTED, estimated_cost_usd=0.001),
            CascadeRung(rung=1, outcome=JudgeOutcome.PASS, cost_basis=CostBasis.PROVIDER_REPORTED, estimated_cost_usd=0.002),
        ]
        assert _aggregate_cost(rungs) == (CostBasis.UNPRICED, None)

    def test_aggregate_cost_of_one_basis_sums_estimates(self) -> None:
        rungs = [
            CascadeRung(rung=0, outcome=JudgeOutcome.PASS, cost_basis=CostBasis.PROVIDER_REPORTED, estimated_cost_usd=0.001),
            CascadeRung(rung=1, outcome=JudgeOutcome.PASS, cost_basis=CostBasis.PROVIDER_REPORTED, estimated_cost_usd=0.002),
        ]
        assert _aggregate_cost(rungs) == (CostBasis.PROVIDER_REPORTED, 0.003)

    def test_escalation_rung_reraises_keyboard_interrupt(self) -> None:
        async def _interrupt() -> JudgeVerdict:
            raise KeyboardInterrupt

        with pytest.raises(KeyboardInterrupt):
            asyncio.run(_run_escalation_rung(_interrupt))

    def test_escalation_rung_reraises_cascade_reservation_rejection(self) -> None:
        async def _reject() -> JudgeVerdict:
            raise CascadeReservationRejectedError("over ceiling")

        with pytest.raises(CascadeReservationRejectedError):
            asyncio.run(_run_escalation_rung(_reject))

    def test_cascade_rung_error_state_validation(self) -> None:
        with pytest.raises(ValueError, match="error_code"):
            CascadeRung(rung=0, outcome=JudgeOutcome.ERROR)
        with pytest.raises(ValueError, match="must not carry a score"):
            CascadeRung(rung=0, outcome=JudgeOutcome.ERROR, error_code=JudgeErrorCode.JUDGE_UNAVAILABLE, score=0.0)
        with pytest.raises(ValueError, match="only an error rung"):
            CascadeRung(rung=0, outcome=JudgeOutcome.PASS, error_code=JudgeErrorCode.JUDGE_UNAVAILABLE)

    def test_distribution_helpers_cover_score_and_unsupported_types(self) -> None:
        question = {"id": "q", "type": "score", "levels": [{"score": 0}, {"score": 1}], "pass_from": 1}
        normalised = _question_distribution(question, "q", {"0": 0.2, "1": 0.8})
        assert normalised == {"0": pytest.approx(0.2), "1": pytest.approx(0.8)}
        assert _pass_confidence_from_distribution(question, "q", True, normalised) == pytest.approx(0.8)

        with pytest.raises(JudgeExecutionError) as distribution_exc:
            _question_distribution({"id": "q", "type": "unsupported"}, "q", {"x": 1.0})
        assert distribution_exc.value.code is JudgeErrorCode.JUDGE_CONFIGURATION

        with pytest.raises(JudgeExecutionError) as confidence_exc:
            _pass_confidence_from_distribution({"id": "q", "type": "unsupported"}, "q", True, {"x": 1.0})
        assert confidence_exc.value.code is JudgeErrorCode.JUDGE_CONFIGURATION


class TestEscalationConfigHelpers:
    def test_escalation_backend_uuid_requires_settings_and_valid_uuid(self) -> None:
        with pytest.raises(JudgeExecutionError) as missing_exc:
            backing_mod._escalation_backend_uuid({})
        assert missing_exc.value.code is JudgeErrorCode.JUDGE_CONFIGURATION

        bad_config = {"cascade": {"enabled": True, "escalate_to": {"kind": "model_backend", "model_backend_id": "not-a-uuid"}}}
        with pytest.raises(JudgeExecutionError) as invalid_exc:
            backing_mod._escalation_backend_uuid(bad_config)
        assert invalid_exc.value.code is JudgeErrorCode.JUDGE_CONFIGURATION

    def test_llm_judge_escalation_backend_id_requires_effective_cascade(self) -> None:
        with pytest.raises(JudgeExecutionError) as exc:
            llm_judge._escalation_backend_id({})
        assert exc.value.code is JudgeErrorCode.JUDGE_CONFIGURATION


class TestDecisionModelCascadeWiring:
    def _definition(self) -> CheckDefinition:
        config = _config(enabled=True)
        return CheckDefinition(
            id=uuid.uuid4(),
            org_id=uuid.uuid4(),
            node_id="node-1",
            name="judge",
            check_type=CheckType.MODEL_JUDGE,
            config=config,
            failure_behaviour="warn",
        )

    def _patch_primary(self, monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
        calls: list[dict[str, Any]] = []

        async def _fake_primary(**kwargs: Any) -> JudgeVerdict:
            calls.append(kwargs)
            return JudgeVerdict(
                outcome=JudgeOutcome.FAIL,
                score=0.2,
                confidence=0.2,
                confidence_kind=JudgeConfidenceKind.VENDOR_CLAIMED_CALIBRATED,
                judge=kwargs["identity"],
            )

        monkeypatch.setattr("farna.core.check_engine.typed_judge_jev.judge_questions_with_jev", _fake_primary)
        return calls

    def _patch_resolution(self, monkeypatch: pytest.MonkeyPatch) -> None:
        row = backing_mod.DecisionModelBackendRow(
            id=uuid.uuid4(),
            vendor="jev",
            model_class="system_one",
            base_url=None,
        )

        async def _fake_load(org_id: uuid.UUID, backing: Any) -> tuple[Any, str]:
            return row, "sk-secret"

        async def _enabled(org_id: uuid.UUID) -> bool:
            return True

        monkeypatch.setattr(backing_mod, "load_decision_model_credentials", _fake_load)
        monkeypatch.setattr(backing_mod, "resolve_typed_judge", _enabled)

    def test_decision_model_escalation_uses_the_supplied_hub(self, monkeypatch: pytest.MonkeyPatch) -> None:
        definition = self._definition()
        self._patch_resolution(monkeypatch)
        self._patch_primary(monkeypatch)
        hub = object()
        escalation_calls: list[tuple[Any, uuid.UUID, Any, Any]] = []

        async def _fake_escalation(active_hub: Any, escalation_id: uuid.UUID, output: Any, check_def: Any) -> JudgeVerdict:
            escalation_calls.append((active_hub, escalation_id, output, check_def))
            return JudgeVerdict(
                outcome=JudgeOutcome.PASS,
                score=0.95,
                confidence=0.95,
                confidence_kind=JudgeConfidenceKind.MODEL_SELF_REPORTED,
                judge=JudgeIdentity(mechanism="model_backend", judge_backend_id=str(escalation_id)),
            )

        monkeypatch.setattr(llm_judge, "judge_model_backend_rung", _fake_escalation)
        verdict = asyncio.run(backing_mod._run_decision_model_judge_verdict(definition.config["backing"], definition.org_id, {"output": "value"}, definition, hub=hub))

        assert verdict.escalated is True
        assert verdict.outcome is JudgeOutcome.PASS
        assert len(escalation_calls) == 1
        assert escalation_calls[0][0] is hub
        assert str(escalation_calls[0][1]) == "11111111-1111-1111-1111-111111111111"

    def test_decision_model_escalation_without_a_hub_is_a_configuration_error(self, monkeypatch: pytest.MonkeyPatch) -> None:
        definition = self._definition()
        self._patch_resolution(monkeypatch)
        self._patch_primary(monkeypatch)
        monkeypatch.setattr("farna.core.pipeline_engine.decorator.get_model_backend_hub", lambda: None)

        verdict = asyncio.run(backing_mod._run_decision_model_judge_verdict(definition.config["backing"], definition.org_id, {"output": "value"}, definition, hub=None))

        assert verdict.outcome is JudgeOutcome.ERROR
        assert verdict.error_code is JudgeErrorCode.JUDGE_CONFIGURATION
        assert verdict.rungs[1].error_code is JudgeErrorCode.JUDGE_CONFIGURATION

    def test_decision_model_reservation_rejection_propagates_untouched(self, monkeypatch: pytest.MonkeyPatch) -> None:
        definition = self._definition()
        self._patch_resolution(monkeypatch)

        async def _reject(*args: Any, **kwargs: Any) -> JudgeVerdict:
            raise CascadeReservationRejectedError("over ceiling")

        monkeypatch.setattr(backing_mod, "run_typed_cascade", _reject)
        with pytest.raises(CascadeReservationRejectedError):
            asyncio.run(backing_mod._run_decision_model_judge_verdict(definition.config["backing"], definition.org_id, {"output": "value"}, definition, hub=object()))


class TestSuiteRunJudgeAsyncWiring:
    def test_decision_model_async_twin_awaits_and_falls_back_to_sync(self, monkeypatch: pytest.MonkeyPatch) -> None:
        check_def = SimpleNamespace(id=uuid.uuid4(), org_id=uuid.uuid4(), config={})
        backing = {"kind": "decision_model", "vendor": "jev", "model_class": "system_one", "allow_hosted_egress": False}
        monkeypatch.setattr(backing_mod, "require_hosted_egress_opt_in", lambda backing, **kwargs: None)

        async_judge = SimpleNamespace(calls=[])

        async def _ajudge(output: Any, definition: Any) -> dict[str, Any]:
            async_judge.calls.append((output, definition.id))
            return {"path": "async"}

        async_judge.ajudge = _ajudge
        cache: dict[tuple[str, str, str, bool], Any] = {}
        monkeypatch.setattr(backing_mod, "build_decision_model_judge_callable", lambda *args, **kwargs: async_judge)

        first = asyncio.run(suite_run_judge._decision_model_judge_async({"output": "x"}, check_def, backing, cache))
        second = asyncio.run(suite_run_judge._decision_model_judge_async({"output": "y"}, check_def, backing, cache))

        assert first == {"path": "async"}
        assert second == {"path": "async"}
        assert len(async_judge.calls) == 2

        def _sync_judge(output: Any, definition: Any) -> dict[str, Any]:
            return {"path": "sync", "output": output}

        monkeypatch.setattr(backing_mod, "build_decision_model_judge_callable", lambda *args, **kwargs: _sync_judge)
        sync_backing = {**backing, "vendor": "other"}
        assert asyncio.run(suite_run_judge._decision_model_judge_async({"output": "x"}, check_def, sync_backing, cache)) == {"path": "sync", "output": {"output": "x"}}

    def test_model_backend_async_twin_awaits_sync_falls_back_and_maps_errors(self) -> None:
        key = "backend-id"
        config = {"model_backend_id": key}
        check_def = SimpleNamespace(id=uuid.uuid4(), org_id=uuid.uuid4(), config=config)

        class _AsyncJudge:
            async def ajudge(self, output: Any, definition: Any) -> dict[str, Any]:
                return {"path": "async"}

        result = asyncio.run(
            suite_run_judge._model_backend_judge_async(
                {"output": "x"},
                check_def,
                config,
                SimpleNamespace(),
                {key: _AsyncJudge()},
            )
        )
        assert result == {"path": "async"}

        def _sync(output: Any, definition: Any) -> dict[str, Any]:
            return {"path": "sync"}

        result = asyncio.run(
            suite_run_judge._model_backend_judge_async(
                {"output": "x"},
                check_def,
                config,
                SimpleNamespace(),
                {key: _sync},
            )
        )
        assert result == {"path": "sync"}

        backend_id = uuid.uuid4()

        class _RaisingJudge:
            def __init__(self, exc: Exception) -> None:
                self._exc = exc

            async def ajudge(self, output: Any, definition: Any) -> dict[str, Any]:
                raise self._exc

        init_exc = BackendInitialisationError(backend_id=backend_id, backend_name="judge", reason="bad credentials", credentials_failed=True)
        with pytest.raises(JudgeExecutionError) as init_exc_info:
            asyncio.run(
                suite_run_judge._model_backend_judge_async(
                    {"output": "x"},
                    check_def,
                    config,
                    SimpleNamespace(),
                    {key: _RaisingJudge(init_exc)},
                )
            )
        assert init_exc_info.value.code is JudgeErrorCode.JUDGE_CONFIGURATION

        with pytest.raises(JudgeExecutionError) as missing_exc_info:
            asyncio.run(
                suite_run_judge._model_backend_judge_async(
                    {"output": "x"},
                    check_def,
                    config,
                    SimpleNamespace(),
                    {key: _RaisingJudge(BackendNotFoundError(backend_id))},
                )
            )
        assert missing_exc_info.value.code is JudgeErrorCode.JUDGE_CONFIGURATION

    def test_suite_run_judge_ajudge_dispatches_decision_and_backend_paths(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(backing_mod, "decision_model_backing", lambda config: {"kind": "decision_model"} if config.get("dm") else None)

        async def _dm_async(*args: Any, **kwargs: Any) -> dict[str, Any]:
            return {"path": "decision"}

        async def _backend_async(*args: Any, **kwargs: Any) -> dict[str, Any]:
            return {"path": "backend"}

        monkeypatch.setattr(suite_run_judge, "_decision_model_judge_async", _dm_async)
        monkeypatch.setattr(suite_run_judge, "_model_backend_judge_async", _backend_async)
        judge = suite_run_judge._SuiteRunJudge(SimpleNamespace())

        dm_def = SimpleNamespace(config={"dm": True})
        backend_def = SimpleNamespace(config={})
        assert asyncio.run(judge.ajudge({}, dm_def)) == {"path": "decision"}
        assert asyncio.run(judge.ajudge({}, backend_def)) == {"path": "backend"}


def test_cascade_escalates_low_confidence_and_failed_rung_is_error() -> None:
    primary = _verdict(outcome=JudgeOutcome.FAIL, confidence=0.4, score=0.4)
    escalated = _verdict(
        outcome=JudgeOutcome.PASS,
        confidence=0.95,
        score=0.95,
        kind=JudgeConfidenceKind.MODEL_SELF_REPORTED,
        judge=_MODEL,
    )

    async def _low_primary() -> JudgeVerdict:
        return primary

    async def _escalate() -> JudgeVerdict:
        return escalated

    result = asyncio.run(
        run_typed_cascade(
            _config(enabled=True),
            primary_kind=JudgeConfidenceKind.VENDOR_CLAIMED_CALIBRATED,
            primary=_low_primary,
            escalation=_escalate,
        )
    )
    assert result.escalated is True
    assert result.outcome is JudgeOutcome.PASS
    assert len(result.rungs) == 2

    async def _failing_escalation() -> JudgeVerdict:
        raise JudgeExecutionError(JudgeErrorCode.JUDGE_UNAVAILABLE, "rung failed")

    failed = asyncio.run(
        run_typed_cascade(
            _config(enabled=True),
            primary_kind=JudgeConfidenceKind.VENDOR_CLAIMED_CALIBRATED,
            primary=_low_primary,
            escalation=_failing_escalation,
        )
    )
    assert failed.outcome is JudgeOutcome.ERROR
    assert failed.error_code is JudgeErrorCode.JUDGE_UNAVAILABLE


def test_model_judge_callable_sync_propagates_reservation_rejection(monkeypatch: pytest.MonkeyPatch) -> None:
    def _reject(*args: Any, **kwargs: Any) -> dict[str, Any]:
        raise CascadeReservationRejectedError("over ceiling")

    monkeypatch.setattr(llm_judge, "_run_judge", _reject)
    callable_judge = llm_judge._ModelJudgeCallable(object(), uuid.uuid4(), _MODEL)
    with pytest.raises(CascadeReservationRejectedError):
        callable_judge({}, SimpleNamespace(config={}))


def test_resolve_typed_judge_without_backend_id_returns_none() -> None:
    check_def = SimpleNamespace(
        check_type=CheckType.MODEL_JUDGE,
        config={"answer_contract": "typed_questions", "backing": {"kind": "model_backend"}},
        org_id=uuid.uuid4(),
    )
    assert llm_judge.resolve_model_judge_callable(check_def) is None
