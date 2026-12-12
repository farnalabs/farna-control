"""FAR-3198 — exhaustive decision tables for the eval and guardrail gates.

These are the two gates that decide whether a failing or violating node
output may continue, so their input space is enumerated COMPLETELY rather
than sampled. Each table is DATA keyed on the closed enum that feeds the
gate, and the totality tests assert every enum member has a row — so a
behaviour added without a decision row fails this suite instead of silently
defaulting.

Real semantics pinned here (quoting the deciding line):

* Eval gate — ``pipeline_engine/eval_persist_order.py:500-501``::

      if not eval_result.passed and eval_def.failure_behaviour == "block":
          raise EvalBlockedError(...)

  ``EvalEngine.evaluate`` mirrors it at ``eval_engine/__init__.py:362-367``
  (``if result.outcome is not JudgeOutcome.PASS``). An ``error`` outcome
  projects to ``passed is False`` (``EvalResult._project_passed_from_outcome``),
  so FAIL and ERROR are handled identically by the gate.

* Guardrail gate — ``core/guardrails/__init__.py:844-862`` (``_detect_block``):
  blocks iff a violation is detected AND ``config.action == GuardrailAction.BLOCK``.
  ``evaluate_guardrails`` raises ``GuardrailBlockedError`` for such a violation
  (lines 708-710). ``observe`` / ``warn`` / ``redact`` / ``escalate`` never
  block here.

* Threshold boundary — ``eval_engine/typed_judge/envelope.py:828-834``
  (``_aggregate_passed``): ``return aggregate >= threshold``. A score EQUAL to
  the threshold PASSES; one just below fails; one just above passes.

* Null threshold — ``envelope.py:575-588`` (``_pass_threshold``): a missing
  threshold RAISES ``JudgeExecutionError`` (fail closed), never "everything
  passes".

* Missing eval result — ``eval_engine/policy_gate.py:141-148``: no
  ``EvalResult`` yields ``Outcome(result=None, ...)`` (undefined, never a
  pass); ``_apply_gate_outcome`` then fails CLOSED on a block gate and logs
  and continues on a warn gate (``guardrails/__init__.py:759-796``).
"""

from __future__ import annotations

import math
import uuid
from datetime import UTC, datetime
from typing import Any, get_args

import pytest
from pydantic import ValidationError

from farna.core.eval_engine import (
    EvalBlockedError,
    EvalDefinition,
    EvalEngine,
    EvalResult,
    EvalType,
    FailureBehaviour,
)
from farna.core.eval_engine.policy_gate import (
    EvalPolicySnapshot,
    EvalResultView,
    EvalView,
    Outcome,
    PolicyGateView,
    resolve_policy_gate,
)
from farna.core.eval_engine.typed_judge import aggregate_typed_answers
from farna.core.eval_engine.typed_judge import envelope as _envelope
from farna.core.eval_engine.typed_judge.envelope import JudgeExecutionError, JudgeOutcome
from farna.core.guardrails import (
    GuardrailAction,
    GuardrailBlockedError,
    GuardrailConfig,
    _apply_gate_outcome,
    _detect_block,
    evaluate_guardrails,
)
from farna.core.pipeline_engine.eval_persist_order import EvalDefDTO, _decide_after_persist

# ---------------------------------------------------------------------------
# The decision tables (the specification)
# ---------------------------------------------------------------------------

#: The eval gate, as a decision table: behaviour -> outcome -> gate action.
#: Driven on BOTH the engine (``EvalEngine.evaluate``) and the production
#: decide seam (``_decide_after_persist``).
EVAL_GATE_DECISION: dict[str, dict[str, str]] = {
    "warn": {"PASS": "continue", "FAIL": "continue", "ERROR": "continue"},
    "block": {"PASS": "continue", "FAIL": "block", "ERROR": "block"},
}

#: The only outcomes the eval engine can produce. FAIL and ERROR both project
#: to ``passed is False`` at the gate; PASS is the sole pass.
_GATE_OUTCOMES = ("PASS", "FAIL", "ERROR")

#: The guardrail gate, as a decision table: action -> "block" | "continue".
#: ``redact`` is a separate (redaction) phase and does not block here; a
#: ``redact`` guardrail can still block via a FIELD policy's ``block`` mode,
#: which is a different axis (``FieldRedactionMode``) — not the guardrail action.
GUARDRAIL_ACTION_DECISION: dict[str, str] = {
    "observe": "continue",
    "warn": "continue",
    "block": "block",
    "redact": "continue",
    "escalate": "continue",
}

#: The threshold gate: (threshold, score) -> passed, from ``aggregate >= threshold``.
THRESHOLD_DECISION: list[tuple[float, float, bool]] = [
    (0.5, 0.49, False),
    (0.5, 0.5, True),  # equal PASSES (envelope.py:834)
    (0.5, 0.51, True),
    (0.0, 0.0, True),  # zero threshold + zero score
    (0.0, 1.0, True),  # zero threshold passes any score
    (1.0, 0.99, False),
    (1.0, 1.0, True),
]

_VIOLATING_PAYLOAD: dict[str, Any] = {"body": "SECRET_leaked"}


# ---------------------------------------------------------------------------
# Builders
# ---------------------------------------------------------------------------


def _regex_def(failure_behaviour: str, *, pattern: str) -> EvalDefinition:
    return EvalDefinition(
        id=uuid.uuid4(),
        org_id=uuid.uuid4(),
        name=f"regex-{failure_behaviour}",
        eval_type=EvalType.REGEX,
        config={"pattern": pattern, "field": "body"},
        failure_behaviour=failure_behaviour,  # type: ignore[arg-type]
    )


def _judge_def(failure_behaviour: str) -> EvalDefinition:
    return EvalDefinition(
        id=uuid.uuid4(),
        org_id=uuid.uuid4(),
        name=f"judge-{failure_behaviour}",
        eval_type=EvalType.MODEL_JUDGE,
        config={},
        failure_behaviour=failure_behaviour,  # type: ignore[arg-type]
    )


def _engine_case(failure_behaviour: str, outcome: str) -> tuple[EvalDefinition, dict[str, Any]]:
    """Build an (eval_def, payload) that the real engine resolves to *outcome*."""
    if outcome == "PASS":
        return _regex_def(failure_behaviour, pattern="HIT"), {"body": "HIT"}
    if outcome == "FAIL":
        return _regex_def(failure_behaviour, pattern="MISS"), {"body": "no match here"}
    # ERROR: a model_judge with no callable produces outcome=error, passed=False.
    return _judge_def(failure_behaviour), {"body": "anything"}


def _result_for_outcome(outcome: str) -> EvalResult:
    """Build the ``EvalResult`` the engine would carry for *outcome*."""
    if outcome == "ERROR":
        return EvalResult(
            run_id=uuid.uuid4(),
            node_id="n",
            eval_id=uuid.uuid4(),
            outcome=JudgeOutcome.ERROR,
            passed=False,
            score=None,
        )
    return EvalResult(
        run_id=uuid.uuid4(),
        node_id="n",
        eval_id=uuid.uuid4(),
        passed=outcome == "PASS",
    )


def _engine_blocks(failure_behaviour: str, outcome: str) -> bool:
    """True iff ``EvalEngine.evaluate`` raises ``EvalBlockedError`` for the case."""
    eval_def, payload = _engine_case(failure_behaviour, outcome)
    try:
        EvalEngine().evaluate(payload, eval_def)
    except EvalBlockedError:
        return True
    return False


def _seam_blocks(failure_behaviour: str, outcome: str) -> bool:
    """True iff the production decide seam raises ``EvalBlockedError``."""
    dto = EvalDefDTO(
        id=uuid.uuid4(),
        org_id=uuid.uuid4(),
        name=f"seam-{failure_behaviour}",
        failure_behaviour=failure_behaviour,
    )
    try:
        _decide_after_persist(dto, _result_for_outcome(outcome), node_id="n")
    except EvalBlockedError:
        return True
    return False


def _guardrail_def(action: str) -> EvalDefinition:
    return EvalDefinition(
        id=uuid.uuid4(),
        org_id=uuid.uuid4(),
        name=f"guardrail-{action}",
        eval_type=EvalType.GUARDRAIL,
        config={"type": "regex", "pattern": "SECRET", "field": "body", "action": action},
        failure_behaviour="warn",
    )


def _violation_result(eval_def: EvalDefinition) -> EvalResult:
    """The raw detection result for *eval_def* against a violating payload."""
    mirrored = eval_def.model_copy(update={"eval_type": EvalType.REGEX, "failure_behaviour": "warn"})
    return EvalEngine().evaluate(_VIOLATING_PAYLOAD, mirrored)


class _GateStub:
    """Minimal gate row for ``_apply_gate_outcome`` (reads ``.id`` on the warn log)."""

    def __init__(self) -> None:
        self.id = uuid.uuid4()


# ---------------------------------------------------------------------------
# Table A — eval gate (behaviour x outcome)
# ---------------------------------------------------------------------------


class TestEvalGateDecisionTable:
    @pytest.mark.parametrize("outcome", _GATE_OUTCOMES)
    @pytest.mark.parametrize("failure_behaviour", sorted(EVAL_GATE_DECISION))
    def test_engine_evaluate_matches_the_table(self, failure_behaviour: str, outcome: str) -> None:
        """``EvalEngine.evaluate`` blocks iff the table says ``block``."""
        assert _engine_blocks(failure_behaviour, outcome) == (EVAL_GATE_DECISION[failure_behaviour][outcome] == "block")

    @pytest.mark.parametrize("outcome", _GATE_OUTCOMES)
    @pytest.mark.parametrize("failure_behaviour", sorted(EVAL_GATE_DECISION))
    def test_production_decide_seam_matches_the_table(self, failure_behaviour: str, outcome: str) -> None:
        """The production ``_decide_after_persist`` seam agrees with the table."""
        assert _seam_blocks(failure_behaviour, outcome) == (EVAL_GATE_DECISION[failure_behaviour][outcome] == "block")

    def test_the_three_builders_produce_distinct_outcomes(self) -> None:
        """The FAIL and ERROR rows are genuinely different paths behind one gate."""
        expected = {"PASS": JudgeOutcome.PASS, "FAIL": JudgeOutcome.FAIL, "ERROR": JudgeOutcome.ERROR}
        for outcome, expected_outcome in expected.items():
            eval_def, payload = _engine_case("warn", outcome)
            result = EvalEngine().evaluate_result(payload, eval_def)
            assert result.outcome is expected_outcome, outcome
            # ERROR and FAIL both project to passed=False at the gate.
            assert result.passed == (outcome == "PASS"), outcome


# ---------------------------------------------------------------------------
# Table B — guardrail gate (action x violation)
# ---------------------------------------------------------------------------


class TestGuardrailActionDecisionTable:
    @pytest.mark.parametrize("action", sorted(GUARDRAIL_ACTION_DECISION))
    def test_detect_block_matches_the_table(self, action: str) -> None:
        """``_detect_block`` blocks a violation iff the action is ``block``."""
        eval_def = _guardrail_def(action)
        decision = _detect_block([eval_def], [_violation_result(eval_def)])
        assert decision.blocked == (GUARDRAIL_ACTION_DECISION[action] == "block")

    @pytest.mark.parametrize("action", sorted(GUARDRAIL_ACTION_DECISION))
    def test_evaluate_guardrails_raises_only_for_block(self, action: str) -> None:
        """``evaluate_guardrails(raise_on_block=True)`` raises only for ``block``."""
        eval_def = _guardrail_def(action)
        raised = False
        try:
            evaluate_guardrails(EvalEngine(), [eval_def], dict(_VIOLATING_PAYLOAD), raise_on_block=True)
        except GuardrailBlockedError:
            raised = True
        assert raised == (GUARDRAIL_ACTION_DECISION[action] == "block")


# ---------------------------------------------------------------------------
# Table C — threshold (threshold x score), including the zero / null cases
# ---------------------------------------------------------------------------


class TestThresholdDecisionTable:
    @pytest.mark.parametrize(("threshold", "score", "expected"), THRESHOLD_DECISION)
    def test_public_aggregate_matches_the_table(self, threshold: float, score: float, expected: bool) -> None:
        """``aggregate_typed_answers`` decides pass/fail the way the table says."""
        question = {
            "id": "q",
            "type": "choice",
            "options": [{"key": "a"}, {"key": "b"}],
            "passing_keys": ["a"],
            "option_scores": {"a": score},
            "weight": 1.0,
        }
        _, aggregate, passed = aggregate_typed_answers([question], {"q": "a"}, {"threshold": threshold})
        assert aggregate == pytest.approx(score)
        assert passed is expected

    def test_equal_to_threshold_passes_at_the_deciding_line(self) -> None:
        """Pin the exact ``aggregate >= threshold`` comparison (envelope.py:834)."""
        assert _envelope._aggregate_passed(False, 0.7, 0.7) is True
        assert _envelope._aggregate_passed(False, math.nextafter(0.7, 0.0), 0.7) is False
        assert _envelope._aggregate_passed(False, math.nextafter(0.7, 1.0), 0.7) is True

    def test_a_null_threshold_raises_rather_than_passing_everything(self) -> None:
        """A missing threshold is a fail-closed error, not an automatic pass."""
        with pytest.raises(JudgeExecutionError):
            _envelope._pass_threshold(None)
        question = {"id": "q", "type": "choice", "options": [{"key": "a"}], "passing_keys": ["a"], "weight": 1.0}
        with pytest.raises(JudgeExecutionError):
            aggregate_typed_answers([question], {"q": "a"}, None)

    def test_a_zero_threshold_is_accepted_and_passes_a_zero_score(self) -> None:
        """Threshold 0.0 is valid and a 0.0 score clears it (0.0 >= 0.0)."""
        assert _envelope._pass_threshold({"threshold": 0.0}) == 0.0
        assert _envelope._aggregate_passed(False, 0.0, 0.0) is True


# ---------------------------------------------------------------------------
# Property 4 — a missing eval result is NOT a pass
# ---------------------------------------------------------------------------


class TestMissingEvalResultIsNotAPass:
    def _snapshot(self, action: str, result_view: EvalResultView | None, *, deleted: bool) -> EvalPolicySnapshot:
        pg = PolicyGateView(
            id=uuid.uuid4(),
            organisation_id=uuid.uuid4(),
            version=1,
            node_id=uuid.uuid4(),
            action=action,
        )
        ev = EvalView(
            id=uuid.uuid4(),
            organisation_id=pg.organisation_id,
            node_id=pg.node_id,
            eval_type="regex",
            deleted_at=datetime.now(UTC) if deleted else None,
        )
        return EvalPolicySnapshot(policy_gate=pg, eval=ev, eval_result=result_view)

    def test_an_absent_result_resolves_undefined_never_pass(self) -> None:
        outcome = resolve_policy_gate(self._snapshot("block", None, deleted=False))
        assert outcome.result is None
        assert outcome.error == "no_eval_result"

    def test_a_soft_deleted_eval_is_undefined_never_pass(self) -> None:
        result_view = EvalResultView(id=uuid.uuid4(), passed=True)
        outcome = resolve_policy_gate(self._snapshot("block", result_view, deleted=True))
        assert outcome.result is None
        assert outcome.error == "no_eval_result"

    def test_an_undefined_outcome_on_a_block_gate_fails_closed(self) -> None:
        gate = _guardrail_def("block")
        outcome = Outcome(result=None, action="block", eval_result_id=None, error="no_eval_result")
        with pytest.raises(GuardrailBlockedError):
            _apply_gate_outcome(outcome, _GateStub(), gate, _violation_result(gate), [])

    def test_an_undefined_outcome_on_a_warn_gate_continues(self) -> None:
        gate = _guardrail_def("warn")
        outcome = Outcome(result=None, action="warn", eval_result_id=None, error="no_eval_result")
        violations: list[Any] = []
        _apply_gate_outcome(outcome, _GateStub(), gate, _violation_result(gate), violations)
        assert not violations


# ---------------------------------------------------------------------------
# Property 1 — an unknown vocabulary value fails CLOSED (at the boundary)
# ---------------------------------------------------------------------------


class TestUnknownVocabularyFailsClosed:
    @pytest.mark.parametrize("value", ["retry", "bogus", ""])
    def test_an_unknown_eval_behaviour_is_rejected_at_the_typed_boundary(self, value: str) -> None:
        """``FailureBehaviour`` is a closed Literal; anything else fails to construct."""
        with pytest.raises(ValidationError):
            EvalDefinition(
                id=uuid.uuid4(),
                org_id=uuid.uuid4(),
                name="x",
                eval_type=EvalType.REGEX,
                config={"pattern": "a", "field": "f"},
                failure_behaviour=value,  # type: ignore[arg-type]
            )

    @pytest.mark.parametrize("value", ["bogus", ""])
    def test_an_unknown_guardrail_action_is_rejected_at_the_typed_boundary(self, value: str) -> None:
        """``GuardrailConfig.action`` is a closed StrEnum; anything else fails."""
        with pytest.raises(ValidationError):
            GuardrailConfig(action=value)  # type: ignore[arg-type]

    def test_an_unknown_guardrail_action_fails_closed_through_the_public_route(self) -> None:
        """An out-of-enum action never reaches the block decision — it raises first."""
        eval_def = _guardrail_def("bogus")
        with pytest.raises(ValidationError):
            evaluate_guardrails(EvalEngine(), [eval_def], dict(_VIOLATING_PAYLOAD), raise_on_block=True)


# ---------------------------------------------------------------------------
# Totality — the load-bearing half: a new behaviour with no row fails here
# ---------------------------------------------------------------------------


def test_eval_gate_table_covers_every_failure_behaviour() -> None:
    """Every ``FailureBehaviour`` member has a decision row (fail-safe default removed)."""
    behaviours = set(get_args(FailureBehaviour))
    assert set(EVAL_GATE_DECISION) == behaviours, f"EVAL_GATE_DECISION must have exactly one row per FailureBehaviour member. Enum={sorted(behaviours)} table={sorted(EVAL_GATE_DECISION)}. A new behaviour needs an explicit decision row here before it can ship."


def test_every_eval_gate_row_declares_all_outcomes() -> None:
    """Each behaviour row decides every outcome — no implicit default."""
    for behaviour, row in EVAL_GATE_DECISION.items():
        assert set(row) == set(_GATE_OUTCOMES), behaviour


def test_guardrail_action_table_covers_every_action() -> None:
    """Every ``GuardrailAction`` member has a block/continue decision."""
    actions = {member.value for member in GuardrailAction}
    assert set(GUARDRAIL_ACTION_DECISION) == actions, f"GUARDRAIL_ACTION_DECISION must have exactly one row per GuardrailAction member. Enum={sorted(actions)} table={sorted(GUARDRAIL_ACTION_DECISION)}. A new guardrail action needs an explicit block/continue row here before it can ship."
