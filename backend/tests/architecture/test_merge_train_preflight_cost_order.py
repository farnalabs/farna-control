"""Workflow-ordering pins for preflight-before-full-validation-cost.

CI never executes ``.github/workflows/`` itself, so this module loads the real
``merge-queue.yml`` and evaluates its conditions in a small deterministic
workflow fake. It proves the mandatory ordering:

* a reliable targeted preflight is required -> build does NOT reserve
  full-validation spend, preflight runs first, and a fast-fail (reproduced
  failing tests) skips validate with NO full-validation reservation made or
  held (settlement observes no validation reservation);
* preflight passes -> the post-preflight ``reserve-validation`` job reserves
  BEFORE validate, and validate runs only when the reservation is accepted;
* no targeted preflight required -> build reserves before validate as before;
* a refused reservation never dispatches validate, and settlement observes no
  reserved validation;
* a preflight job that failed to execute on infrastructure (not a reproduced
  test failure) still reserves and preserves the full validation path, and
  still fails closed when the ledger refuses the reservation.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[3]
WORKFLOW_PATH = REPO_ROOT / ".github" / "workflows" / "merge-queue.yml"

PREFLIGHT_PASSED = "passed"
PREFLIGHT_INCONCLUSIVE = "inconclusive"
PREFLIGHT_FAST_FAIL = "fast_fail"
PREFLIGHT_INFRA_FAILURE = "infra_failure"

_RESERVATION_JOB = "reserve-validation"
_BUILD_COST_STEP_ID = "cost_reserve"
_PREFLIGHT_PLAN_STEP_ID = "preflight_plan"
_SETTLE_STEP_NAME = "Settle merge-cost ledger reservations from GitHub records"

_TOKEN_PATTERN = re.compile(
    r"\s*(?:"
    r"(?P<string>'(?:[^']|'')*'|\"(?:[^\"]|\"\")*\")"
    r"|(?P<operator>==|!=|&&|\|\||[()!])"
    r"|(?P<number>\d+(?:\.\d+)?)"
    r"|(?P<identifier>[A-Za-z_][A-Za-z0-9_.-]*)"
    r")"
)


def _workflow() -> dict[str, Any]:
    data = yaml.safe_load(WORKFLOW_PATH.read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    return data


def _steps(job: dict[str, Any]) -> list[dict[str, Any]]:
    return [step for step in (job.get("steps") or []) if isinstance(step, dict)]


def _step_with_id(job: dict[str, Any], step_id: str) -> dict[str, Any]:
    for step in _steps(job):
        if step.get("id") == step_id:
            return step
    raise AssertionError(f"merge-queue.yml job has no step id {step_id!r}")


def _tokenize(expression: str) -> list[tuple[str, str]]:
    tokens: list[tuple[str, str]] = []
    position = 0
    length = len(expression)
    while position < length:
        if expression[position].isspace():
            position += 1
            continue
        match = _TOKEN_PATTERN.match(expression, position)
        if match is None:
            raise AssertionError(f"unsupported workflow expression token at {expression[position : position + 24]!r}")
        kind = next(name for name in ("string", "operator", "number", "identifier") if match.group(name) is not None)
        tokens.append((kind, match.group(kind)))
        position = match.end()
    return tokens


class _ExpressionParser:
    """Minimal evaluator for the GitHub-expression subset used by the train."""

    def __init__(self, tokens: list[tuple[str, str]], context: dict[str, Any]) -> None:
        self._tokens = tokens
        self._context = context
        self._position = 0

    def parse(self) -> Any:
        value = self._parse_or()
        if self._position != len(self._tokens):
            raise AssertionError(f"unexpected trailing expression token {self._tokens[self._position]!r}")
        return value

    def _peek(self) -> tuple[str, str] | None:
        if self._position >= len(self._tokens):
            return None
        return self._tokens[self._position]

    def _take(self) -> tuple[str, str]:
        token = self._peek()
        if token is None:
            raise AssertionError("unexpected end of workflow expression")
        self._position += 1
        return token

    def _accept(self, operator: str) -> bool:
        if self._peek() == ("operator", operator):
            self._position += 1
            return True
        return False

    def _parse_or(self) -> Any:
        value = self._parse_and()
        while self._accept("||"):
            right = self._parse_and()
            value = bool(value) or bool(right)
        return value

    def _parse_and(self) -> Any:
        value = self._parse_not()
        while self._accept("&&"):
            right = self._parse_not()
            value = bool(value) and bool(right)
        return value

    def _parse_not(self) -> Any:
        if self._accept("!"):
            return not bool(self._parse_not())
        return self._parse_comparison()

    def _parse_comparison(self) -> Any:
        left = self._parse_primary()
        token = self._peek()
        if token == ("operator", "=="):
            self._take()
            return left == self._parse_primary()
        if token == ("operator", "!="):
            self._take()
            return left != self._parse_primary()
        return left

    def _parse_primary(self) -> Any:
        kind, value = self._take()
        if kind == "string":
            quote = value[0]
            return value[1:-1].replace(quote * 2, quote)
        if kind == "number":
            return float(value) if "." in value else int(value)
        if kind == "operator":
            if value != "(":
                raise AssertionError(f"unexpected operator {value!r}")
            result = self._parse_or()
            closing = self._take()
            if closing != ("operator", ")"):
                raise AssertionError(f"expected closing parenthesis, got {closing!r}")
            return result
        if self._peek() == ("operator", "("):
            self._take()
            closing = self._take()
            if closing != ("operator", ")"):
                raise AssertionError(f"expected closing parenthesis after function call, got {closing!r}")
            return self._call_function(value)
        return self._resolve(value)

    def _call_function(self, name: str) -> bool:
        if name in ("always", "success"):
            return True
        if name in ("failure", "cancelled"):
            return False
        raise AssertionError(f"unsupported workflow function {name!r}")

    def _resolve(self, identifier: str) -> Any:
        current: Any = self._context
        for part in identifier.split("."):
            if not isinstance(current, dict) or part not in current:
                return ""
            current = current[part]
        return current


def _evaluate_expression(expression: Any, context: dict[str, Any]) -> bool:
    text = str(expression or "").strip()
    if text.startswith("${{") and text.endswith("}}"):
        text = text[3:-2].strip()
    parser = _ExpressionParser(_tokenize(text), context)
    return bool(parser.parse())


def _simulate(
    *,
    preflight_required: bool,
    preflight_scenario: str,
    reserve_refused: bool = False,
) -> dict[str, Any]:
    """Run the workflow's real conditions for one scenario.

    ``preflight_scenario`` describes what the targeted preflight job does when
    it runs: passed, inconclusive, fast_fail (reproduced failing tests), or
    infra_failure (job failed to execute, no reproduced test failure).
    """
    workflow = _workflow()
    jobs = workflow["jobs"]
    build = jobs["build"]
    preflight = jobs["preflight"]
    reserve_validation = jobs[_RESERVATION_JOB]
    validate = jobs["validate"]
    merge = jobs["merge"]
    selection = "backend/tests/unit/test_a.py" if preflight_required else ""

    build_ctx = {
        "steps": {
            "build": {"outputs": {"should_validate": "true"}},
            "fingerprint_guard": {"outputs": {"blocked": "false"}},
            _PREFLIGHT_PLAN_STEP_ID: {
                "outputs": {
                    "preflight_required": "true" if preflight_required else "false",
                    "preflight_selection": selection,
                }
            },
        }
    }
    build_reserve_runs = _evaluate_expression(_step_with_id(build, _BUILD_COST_STEP_ID).get("if"), build_ctx)
    build_reserved = False
    build_result = "success"
    if build_reserve_runs:
        if reserve_refused:
            build_result = "failure"
        else:
            build_reserved = True
    build_outputs = {
        "branch_ref": "merge-train-1",
        "should_validate": "true",
        "revalidation_blocked": "false",
        "cost_validation_reserved": "true" if build_reserved else "",
        "preflight_required": "true" if preflight_required else "false",
        "preflight_selection": selection,
    }

    preflight_ctx = {"needs": {"build": {"result": build_result, "outputs": build_outputs}}}
    preflight_runs = _evaluate_expression(preflight.get("if"), preflight_ctx)
    preflight_result = "skipped"
    preflight_outputs = {
        "preflight_fast_fail": "",
        "preflight_outcome": "",
        "preflight_reason": "",
        "preflight_failing_files": "",
    }
    if preflight_runs:
        if preflight_scenario == PREFLIGHT_FAST_FAIL:
            preflight_result = "success"
            preflight_outputs["preflight_fast_fail"] = "true"
            preflight_outputs["preflight_outcome"] = "failed"
        elif preflight_scenario in (PREFLIGHT_PASSED, PREFLIGHT_INCONCLUSIVE):
            preflight_result = "success"
            preflight_outputs["preflight_fast_fail"] = "false"
            preflight_outputs["preflight_outcome"] = preflight_scenario
        elif preflight_scenario == PREFLIGHT_INFRA_FAILURE:
            preflight_result = "failure"
        else:
            raise AssertionError(f"unsupported preflight scenario {preflight_scenario!r}")

    reserve_ctx = {
        "needs": {
            "build": {"result": build_result, "outputs": build_outputs},
            "preflight": {"result": preflight_result, "outputs": preflight_outputs},
        }
    }
    reserve_runs = _evaluate_expression(reserve_validation.get("if"), reserve_ctx)
    reserve_reserved = False
    reserve_result = "skipped"
    if reserve_runs:
        if reserve_refused:
            reserve_result = "failure"
        else:
            reserve_result = "success"
            reserve_reserved = True
    reserve_outputs = {"reserved": "true" if reserve_reserved else ""}

    validate_ctx = {
        "needs": {
            "build": {"result": build_result, "outputs": build_outputs},
            "preflight": {"result": preflight_result, "outputs": preflight_outputs},
            _RESERVATION_JOB: {"result": reserve_result, "outputs": reserve_outputs},
        }
    }
    validate_runs = _evaluate_expression(validate.get("if"), validate_ctx)

    settle_step = next(step for step in _steps(merge) if step.get("name") == _SETTLE_STEP_NAME)
    settle_expression = (settle_step.get("env") or {}).get("VALIDATION_RESERVED")
    settle_ctx = {
        "needs": {
            "build": {"result": build_result, "outputs": build_outputs},
            _RESERVATION_JOB: {"result": reserve_result, "outputs": reserve_outputs},
        }
    }
    settlement_reserved = _evaluate_expression(settle_expression, settle_ctx)
    return {
        "build_reserve_runs": build_reserve_runs,
        "build_reserved": build_reserved,
        "build_result": build_result,
        "preflight_runs": preflight_runs,
        "preflight_result": preflight_result,
        "reserve_runs": reserve_runs,
        "reserve_reserved": reserve_reserved,
        "reserve_result": reserve_result,
        "validate_runs": validate_runs,
        "settlement_reserved": settlement_reserved,
    }


def test_build_plans_preflight_before_deciding_on_the_validation_reservation() -> None:
    jobs = _workflow()["jobs"]
    build_steps = _steps(jobs["build"])
    plan_index = next(index for index, step in enumerate(build_steps) if step.get("id") == _PREFLIGHT_PLAN_STEP_ID)
    reserve_index = next(index for index, step in enumerate(build_steps) if step.get("id") == _BUILD_COST_STEP_ID)
    assert plan_index < reserve_index
    assert jobs["preflight"]["needs"] == ["eligibility-gate", "build"]
    assert jobs[_RESERVATION_JOB]["needs"] == ["build", "preflight"]
    assert "reserve-validation" in jobs["validate"]["needs"]


def test_required_preflight_fast_fail_skips_validate_without_any_reservation() -> None:
    result = _simulate(preflight_required=True, preflight_scenario=PREFLIGHT_FAST_FAIL)

    assert result["build_reserve_runs"] is False
    assert result["build_reserved"] is False
    assert result["preflight_runs"] is True
    assert result["preflight_result"] == "success"
    assert result["reserve_runs"] is False
    assert result["reserve_reserved"] is False
    assert result["validate_runs"] is False
    assert result["settlement_reserved"] is False


def test_required_preflight_pass_reserves_after_preflight_before_validate() -> None:
    result = _simulate(preflight_required=True, preflight_scenario=PREFLIGHT_PASSED)

    assert result["build_reserve_runs"] is False
    assert result["build_reserved"] is False
    assert result["preflight_runs"] is True
    assert result["preflight_result"] == "success"
    assert result["reserve_runs"] is True
    assert result["reserve_reserved"] is True
    assert result["validate_runs"] is True
    assert result["settlement_reserved"] is True


def test_required_preflight_inconclusive_still_reserves_before_validate() -> None:
    result = _simulate(preflight_required=True, preflight_scenario=PREFLIGHT_INCONCLUSIVE)

    assert result["build_reserved"] is False
    assert result["reserve_runs"] is True
    assert result["reserve_reserved"] is True
    assert result["validate_runs"] is True


def test_no_required_preflight_reserves_in_build_before_validate() -> None:
    result = _simulate(preflight_required=False, preflight_scenario=PREFLIGHT_INFRA_FAILURE)

    assert result["build_reserve_runs"] is True
    assert result["build_reserved"] is True
    assert result["preflight_runs"] is False
    assert result["reserve_runs"] is False
    assert result["validate_runs"] is True
    assert result["settlement_reserved"] is True


@pytest.mark.parametrize(
    ("preflight_required", "scenario"),
    [
        (True, PREFLIGHT_PASSED),
        (False, PREFLIGHT_INFRA_FAILURE),
    ],
)
def test_refused_reservation_never_dispatches_validate(preflight_required: bool, scenario: str) -> None:
    result = _simulate(
        preflight_required=preflight_required,
        preflight_scenario=scenario,
        reserve_refused=True,
    )

    assert result["build_reserved"] is False
    assert result["reserve_reserved"] is False
    assert result["validate_runs"] is False
    assert result["settlement_reserved"] is False


def test_preflight_infra_failure_preserves_full_validation_and_fails_closed_on_refusal() -> None:
    preserved = _simulate(preflight_required=True, preflight_scenario=PREFLIGHT_INFRA_FAILURE)

    assert preserved["build_reserve_runs"] is False
    assert preserved["build_reserved"] is False
    assert preserved["preflight_runs"] is True
    assert preserved["preflight_result"] == "failure"
    assert preserved["reserve_runs"] is True
    assert preserved["reserve_reserved"] is True
    assert preserved["validate_runs"] is True
    assert preserved["settlement_reserved"] is True

    refused = _simulate(
        preflight_required=True,
        preflight_scenario=PREFLIGHT_INFRA_FAILURE,
        reserve_refused=True,
    )
    assert refused["reserve_runs"] is True
    assert refused["reserve_reserved"] is False
    assert refused["reserve_result"] == "failure"
    assert refused["validate_runs"] is False
    assert refused["settlement_reserved"] is False
