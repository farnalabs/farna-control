"""FAR-3198 — exhaustive decision tables for the check and guardrail gates.

These are the two gates that decide whether a failing or violating node
output may continue, so their input space is enumerated COMPLETELY rather
than sampled. Each table is DATA keyed on the closed enum that feeds the
gate, and the totality tests assert every enum member has a row — so a
behaviour added without a decision row fails this suite instead of silently
defaulting.

Real semantics pinned here (quoting the deciding line):

* Check gate — ``pipeline_engine/check_persist_order.py:500-501``::

      if not check_result.passed and check_def.failure_behaviour == "block":
          raise CheckBlockedError(...)

  ``CheckEngine.evaluate`` mirrors it at ``check_engine/__init__.py:362-367``
  (``if result.outcome is not JudgeOutcome.PASS``). An ``error`` outcome
  projects to ``passed is False`` (``CheckResult._project_passed_from_outcome``),
  so FAIL and ERROR are handled identically by the gate.

* Guardrail gate — ``core/guardrails/__init__.py`` (``_detect_block``):
  fails closed iff a violation is detected AND ``config.action`` is
  ``block`` or ``escalate``. FAR-1694 S5: a direct ``escalate`` action has no
  suspension primitive at this synchronous seam, so it fails CLOSED like
  ``block`` (never a silent continue). ``evaluate_guardrails`` raises
  ``GuardrailBlockedError`` for such a violation. ``observe`` / ``warn`` /
  ``redact`` never block here.

* Threshold boundary — ``check_engine/typed_judge/envelope.py:828-834``
  (``_aggregate_passed``): ``return aggregate >= threshold``. A score EQUAL to
  the threshold PASSES; one just below fails; one just above passes.

* Null threshold — ``envelope.py:575-588`` (``_pass_threshold``): a missing
  threshold RAISES ``JudgeExecutionError`` (fail closed), never "everything
  passes".

* Missing check result — ``check_engine/policy_gate.py:141-148``: no
  ``CheckResult`` yields ``Outcome(result=None, ...)`` (undefined, never a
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

from farna.core.check_engine import (
    CheckBlockedError,
    CheckDefinition,
    CheckEngine,
    CheckResult,
    CheckType,
    FailureBehaviour,
)
from farna.core.check_engine.policy_gate import (
    CheckPolicySnapshot,
    CheckResultView,
    CheckView,
    Outcome,
    PolicyGateView,
    resolve_policy_gate,
)
from farna.core.check_engine.typed_judge import aggregate_typed_answers
from farna.core.check_engine.typed_judge import envelope as _envelope
from farna.core.check_engine.typed_judge.envelope import JudgeExecutionError, JudgeOutcome
from farna.core.guardrails import (
    GuardrailAction,
    GuardrailBlockedError,
    GuardrailConfig,
    _apply_gate_outcome,
    _detect_block,
    evaluate_guardrails,
)
from farna.core.pipeline_engine.check_persist_order import CheckDefDTO, _decide_after_persist

# ---------------------------------------------------------------------------
# The decision tables (the specification)
# ---------------------------------------------------------------------------

#: The check gate, as a decision table: behaviour -> outcome -> gate action.
#: Driven on BOTH the engine (``CheckEngine.evaluate``) and the production
#: decide seam (``_decide_after_persist``).
CHECK_GATE_DECISION: dict[str, dict[str, str]] = {
    "warn": {"PASS": "continue", "FAIL": "continue", "ERROR": "continue"},
    "block": {"PASS": "continue", "FAIL": "block", "ERROR": "block"},
}

#: The only outcomes the check engine can produce. FAIL and ERROR both project
#: to ``passed is False`` at the gate; PASS is the sole pass.
_GATE_OUTCOMES = ("PASS", "FAIL", "ERROR")

#: The guardrail gate, as a decision table: action -> "block" (fails closed) | "continue".
#: ``redact`` is a separate (redaction) phase and does not block here; a
#: ``redact`` guardrail can still block via a FIELD policy's ``block`` mode,
#: which is a different axis (``FieldRedactionMode``) — not the guardrail action.
#: ``escalate`` fails closed at this synchronous seam (FAR-1694 S5): there is
#: no suspension primitive here (in-loop escalate suspends at the sandbox
#: interception seam instead).
GUARDRAIL_ACTION_DECISION: dict[str, str] = {
    "observe": "continue",
    "warn": "continue",
    "block": "block",
    "redact": "continue",
    "escalate": "block",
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


def _regex_def(failure_behaviour: str, *, pattern: str) -> CheckDefinition:
    return CheckDefinition(
        id=uuid.uuid4(),
        org_id=uuid.uuid4(),
        name=f"regex-{failure_behaviour}",
        check_type=CheckType.REGEX,
        config={"pattern": pattern, "field": "body"},
        failure_behaviour=failure_behaviour,  # type: ignore[arg-type]
    )


def _judge_def(failure_behaviour: str) -> CheckDefinition:
    return CheckDefinition(
        id=uuid.uuid4(),
        org_id=uuid.uuid4(),
        name=f"judge-{failure_behaviour}",
        check_type=CheckType.MODEL_JUDGE,
        config={},
        failure_behaviour=failure_behaviour,  # type: ignore[arg-type]
    )


def _engine_case(failure_behaviour: str, outcome: str) -> tuple[CheckDefinition, dict[str, Any]]:
    """Build an (check_def, payload) that the real engine resolves to *outcome*."""
    if outcome == "PASS":
        return _regex_def(failure_behaviour, pattern="HIT"), {"body": "HIT"}
    if outcome == "FAIL":
        return _regex_def(failure_behaviour, pattern="MISS"), {"body": "no match here"}
    # ERROR: a model_judge with no callable produces outcome=error, passed=False.
    return _judge_def(failure_behaviour), {"body": "anything"}


def _result_for_outcome(outcome: str) -> CheckResult:
    """Build the ``CheckResult`` the engine would carry for *outcome*."""
    if outcome == "ERROR":
        return CheckResult(
            run_id=uuid.uuid4(),
            node_id="n",
            check_id=uuid.uuid4(),
            outcome=JudgeOutcome.ERROR,
            passed=False,
            score=None,
        )
    return CheckResult(
        run_id=uuid.uuid4(),
        node_id="n",
        check_id=uuid.uuid4(),
        passed=outcome == "PASS",
    )


def _engine_blocks(failure_behaviour: str, outcome: str) -> bool:
    """True iff ``CheckEngine.evaluate`` raises ``CheckBlockedError`` for the case."""
    check_def, payload = _engine_case(failure_behaviour, outcome)
    try:
        CheckEngine().evaluate(payload, check_def)
    except CheckBlockedError:
        return True
    return False


def _seam_blocks(failure_behaviour: str, outcome: str) -> bool:
    """True iff the production decide seam raises ``CheckBlockedError``."""
    dto = CheckDefDTO(
        id=uuid.uuid4(),
        org_id=uuid.uuid4(),
        name=f"seam-{failure_behaviour}",
        failure_behaviour=failure_behaviour,
    )
    try:
        _decide_after_persist(dto, _result_for_outcome(outcome), node_id="n")
    except CheckBlockedError:
        return True
    return False


def _guardrail_def(action: str) -> CheckDefinition:
    return CheckDefinition(
        id=uuid.uuid4(),
        org_id=uuid.uuid4(),
        name=f"guardrail-{action}",
        check_type=CheckType.GUARDRAIL,
        config={"type": "regex", "pattern": "SECRET", "field": "body", "action": action},
        failure_behaviour="warn",
    )


def _violation_result(check_def: CheckDefinition) -> CheckResult:
    """The raw detection result for *check_def* against a violating payload."""
    mirrored = check_def.model_copy(update={"check_type": CheckType.REGEX, "failure_behaviour": "warn"})
    return CheckEngine().evaluate(_VIOLATING_PAYLOAD, mirrored)


class _GateStub:
    """Minimal gate row for ``_apply_gate_outcome`` (reads ``.id`` on the warn log)."""

    def __init__(self) -> None:
        self.id = uuid.uuid4()


# ---------------------------------------------------------------------------
# Table A — check gate (behaviour x outcome)
# ---------------------------------------------------------------------------


class TestCheckGateDecisionTable:
    @pytest.mark.parametrize("outcome", _GATE_OUTCOMES)
    @pytest.mark.parametrize("failure_behaviour", sorted(CHECK_GATE_DECISION))
    def test_engine_evaluate_matches_the_table(self, failure_behaviour: str, outcome: str) -> None:
        """``CheckEngine.evaluate`` blocks iff the table says ``block``."""
        assert _engine_blocks(failure_behaviour, outcome) == (CHECK_GATE_DECISION[failure_behaviour][outcome] == "block")

    @pytest.mark.parametrize("outcome", _GATE_OUTCOMES)
    @pytest.mark.parametrize("failure_behaviour", sorted(CHECK_GATE_DECISION))
    def test_production_decide_seam_matches_the_table(self, failure_behaviour: str, outcome: str) -> None:
        """The production ``_decide_after_persist`` seam agrees with the table."""
        assert _seam_blocks(failure_behaviour, outcome) == (CHECK_GATE_DECISION[failure_behaviour][outcome] == "block")

    def test_the_three_builders_produce_distinct_outcomes(self) -> None:
        """The FAIL and ERROR rows are genuinely different paths behind one gate."""
        expected = {"PASS": JudgeOutcome.PASS, "FAIL": JudgeOutcome.FAIL, "ERROR": JudgeOutcome.ERROR}
        for outcome, expected_outcome in expected.items():
            check_def, payload = _engine_case("warn", outcome)
            result = CheckEngine().evaluate_result(payload, check_def)
            assert result.outcome is expected_outcome, outcome
            # ERROR and FAIL both project to passed=False at the gate.
            assert result.passed == (outcome == "PASS"), outcome


# ---------------------------------------------------------------------------
# Table B — guardrail gate (action x violation)
# ---------------------------------------------------------------------------


class TestGuardrailActionDecisionTable:
    @pytest.mark.parametrize("action", sorted(GUARDRAIL_ACTION_DECISION))
    def test_detect_block_matches_the_table(self, action: str) -> None:
        """``_detect_block`` fails closed a violation iff the table says ``block``."""
        check_def = _guardrail_def(action)
        decision = _detect_block([check_def], [_violation_result(check_def)])
        assert decision.blocked == (GUARDRAIL_ACTION_DECISION[action] == "block")

    @pytest.mark.parametrize("action", sorted(GUARDRAIL_ACTION_DECISION))
    def test_evaluate_guardrails_raises_only_for_block(self, action: str) -> None:
        """``evaluate_guardrails(raise_on_block=True)`` raises iff the table says ``block``."""
        check_def = _guardrail_def(action)
        raised = False
        try:
            evaluate_guardrails(CheckEngine(), [check_def], dict(_VIOLATING_PAYLOAD), raise_on_block=True)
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
# Property 4 — a missing check result is NOT a pass
# ---------------------------------------------------------------------------


class TestMissingCheckResultIsNotAPass:
    def _snapshot(self, action: str, result_view: CheckResultView | None, *, deleted: bool) -> CheckPolicySnapshot:
        pg = PolicyGateView(
            id=uuid.uuid4(),
            organisation_id=uuid.uuid4(),
            version=1,
            node_id=uuid.uuid4(),
            action=action,
        )
        ev = CheckView(
            id=uuid.uuid4(),
            organisation_id=pg.organisation_id,
            node_id=pg.node_id,
            check_type="regex",
            deleted_at=datetime.now(UTC) if deleted else None,
        )
        return CheckPolicySnapshot(policy_gate=pg, check=ev, check_result=result_view)

    def test_an_absent_result_resolves_undefined_never_pass(self) -> None:
        outcome = resolve_policy_gate(self._snapshot("block", None, deleted=False))
        assert outcome.result is None
        assert outcome.error == "no_check_result"

    def test_a_soft_deleted_check_is_undefined_never_pass(self) -> None:
        result_view = CheckResultView(id=uuid.uuid4(), passed=True)
        outcome = resolve_policy_gate(self._snapshot("block", result_view, deleted=True))
        assert outcome.result is None
        assert outcome.error == "no_check_result"

    def test_an_undefined_outcome_on_a_block_gate_fails_closed(self) -> None:
        gate = _guardrail_def("block")
        outcome = Outcome(result=None, action="block", check_result_id=None, error="no_check_result")
        with pytest.raises(GuardrailBlockedError):
            _apply_gate_outcome(outcome, _GateStub(), gate, _violation_result(gate), [])

    def test_an_undefined_outcome_on_a_warn_gate_continues(self) -> None:
        gate = _guardrail_def("warn")
        outcome = Outcome(result=None, action="warn", check_result_id=None, error="no_check_result")
        violations: list[Any] = []
        _apply_gate_outcome(outcome, _GateStub(), gate, _violation_result(gate), violations)
        assert not violations


# ---------------------------------------------------------------------------
# Property 1 — an unknown vocabulary value fails CLOSED (at the boundary)
# ---------------------------------------------------------------------------


class TestUnknownVocabularyFailsClosed:
    @pytest.mark.parametrize("value", ["retry", "bogus", ""])
    def test_an_unknown_check_behaviour_is_rejected_at_the_typed_boundary(self, value: str) -> None:
        """``FailureBehaviour`` is a closed Literal; anything else fails to construct."""
        with pytest.raises(ValidationError):
            CheckDefinition(
                id=uuid.uuid4(),
                org_id=uuid.uuid4(),
                name="x",
                check_type=CheckType.REGEX,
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
        check_def = _guardrail_def("bogus")
        with pytest.raises(ValidationError):
            evaluate_guardrails(CheckEngine(), [check_def], dict(_VIOLATING_PAYLOAD), raise_on_block=True)


# ---------------------------------------------------------------------------
# Totality — the load-bearing half: a new behaviour with no row fails here
# ---------------------------------------------------------------------------


def test_check_gate_table_covers_every_failure_behaviour() -> None:
    """Every ``FailureBehaviour`` member has a decision row (fail-safe default removed)."""
    behaviours = set(get_args(FailureBehaviour))
    assert set(CHECK_GATE_DECISION) == behaviours, f"CHECK_GATE_DECISION must have exactly one row per FailureBehaviour member. Enum={sorted(behaviours)} table={sorted(CHECK_GATE_DECISION)}. A new behaviour needs an explicit decision row here before it can ship."


def test_every_check_gate_row_declares_all_outcomes() -> None:
    """Each behaviour row decides every outcome — no implicit default."""
    for behaviour, row in CHECK_GATE_DECISION.items():
        assert set(row) == set(_GATE_OUTCOMES), behaviour


def test_guardrail_action_table_covers_every_action() -> None:
    """Every ``GuardrailAction`` member has a block/continue decision."""
    actions = {member.value for member in GuardrailAction}
    assert set(GUARDRAIL_ACTION_DECISION) == actions, f"GUARDRAIL_ACTION_DECISION must have exactly one row per GuardrailAction member. Enum={sorted(actions)} table={sorted(GUARDRAIL_ACTION_DECISION)}. A new guardrail action needs an explicit block/continue row here before it can ship."
