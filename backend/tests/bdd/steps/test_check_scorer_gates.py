"""Step definitions for the ``model_judge`` and ``regex`` check scorer BDD features.

Wires up ``checks/check_model_judge.feature`` and ``checks/check_regex.feature`` — two
feature files that shipped under ``tests/bdd/features/checks/`` but were never bound
to a step module, so their scenarios never executed. The steps drive the real ``farna.core.check_engine`` so the
scenarios lock the actual scorer contracts: regex scoring against an output
field, LLM-as-judge callable wiring (incl. a dedicated judge model backend and
the guarded rubric prompt), warn-vs-block ``failure_behaviour``, and the
``CheckBlockedError`` / ``check_failed`` run transition.
"""

import json
import uuid
from typing import Any

import pytest
from pytest_bdd import given, parsers, scenarios, then, when

from farna.core.check_engine import CheckBlockedError, CheckDefinition, ModelJudgeCallable

ORG_ID = uuid.UUID("00000000-0000-0000-0000-000000000001")

# Deliberately unsuppressed: a missing/renamed feature file must fail
# collection loudly, never silently drop its scenarios (14 -> 8).
scenarios("../features/checks/check_regex.feature")
scenarios("../features/checks/check_model_judge.feature")


@pytest.fixture
def ctx():
    """Shared mutable context dict for the regex / model_judge scorer scenarios."""
    return {}


def _reset_ctx(ctx: dict[str, Any], check_type: str, check_name: str, node_name: str) -> None:
    ctx.clear()
    ctx.update(
        node_name=node_name,
        check_name=check_name,
        check_type=check_type,
        check_config={"field": "code"} if check_type == "model_judge" else {},
        failure_behaviour="warn",
        check_output={},
        check_result=None,
        check_error=None,
        check_run=False,
        execution_continued=False,
        run_status=None,
        callable_captured={},
    )


@given(parsers.parse('node "{node_name}" has a regex check "{check_name}"'))
def _node_has_regex_check(node_name: str, check_name: str, ctx) -> None:
    _reset_ctx(ctx, "regex", check_name, node_name)


@given(parsers.parse('node "{node_name}" has an model_judge scorer check "{check_name}"'))
def _node_has_model_judge_check(node_name: str, check_name: str, ctx) -> None:
    _reset_ctx(ctx, "model_judge", check_name, node_name)


@given(parsers.parse('the check config has pattern "{pattern}"'))
def _check_config_pattern(pattern: str, ctx) -> None:
    ctx["check_config"]["pattern"] = pattern


@given(parsers.parse('the check config has field "{field}"'))
def _check_config_field(field: str, ctx) -> None:
    ctx["check_config"]["field"] = field


@given(parsers.parse('the check config has rubric with criteria "{criteria}"'))
def _check_config_rubric_criteria(criteria: str, ctx) -> None:
    ctx["check_config"]["rubric"] = {"criteria": [part.strip() for part in criteria.split(",")]}


@given(parsers.parse('the check config specifies model_backend_id "{backend_id}"'))
def _check_config_model_backend(backend_id: str, ctx) -> None:
    ctx["check_config"]["model_backend_id"] = backend_id


@given(parsers.parse('the check config has rubric_prompt "{prompt}"'))
def _check_config_rubric_prompt(prompt: str, ctx) -> None:
    ctx["check_config"]["rubric_prompt"] = prompt


@given(parsers.parse("the check has pass_threshold {threshold}"))
def _check_pass_threshold(threshold: float, ctx) -> None:
    ctx["pass_threshold"] = float(threshold)


@given(parsers.parse('the check has failure_behaviour "{behaviour}"'))
def _check_failure_behaviour(behaviour: str, ctx) -> None:
    ctx["failure_behaviour"] = behaviour


@when(parsers.parse("the node outputs {output_json}"))
def _node_outputs(output_json: str, ctx) -> None:
    ctx["check_output"] = json.loads(output_json)


@when(parsers.parse("the model_judge scorer callable returns {result_json}"))
def _model_judge_callable_returns(result_json: str, ctx) -> None:
    ctx["model_judge_result"] = json.loads(result_json)
    ctx["use_model_judge_callable"] = True


@when("no model_judge callable is configured")
def _no_model_judge_callable_configured(ctx) -> None:
    ctx["model_judge_result"] = None
    ctx["use_model_judge_callable"] = False


@when("the check engine invokes the model_judge callable")
def _check_engine_invokes_callable(ctx) -> None:
    ctx.setdefault("use_model_judge_callable", True)
    _run_check(ctx)


@when(parsers.parse('the check config is missing "{key}"'))
def _check_config_missing(key: str, ctx) -> None:
    ctx["check_config"].pop(key, None)


def _run_check(ctx: dict[str, Any]) -> None:
    """Run the configured check through the real engine, once per scenario."""
    if ctx.get("check_run"):
        return
    ctx["check_run"] = True

    from farna.core.check_engine import CheckEngine

    check_def = CheckDefinition(
        id=uuid.uuid4(),
        org_id=ORG_ID,
        name=ctx["check_name"],
        check_type=ctx["check_type"],
        config=dict(ctx.get("check_config", {})),
        node_id=ctx.get("node_name"),
        pass_threshold=ctx.get("pass_threshold"),
        failure_behaviour=ctx.get("failure_behaviour", "warn"),
    )
    engine = CheckEngine()
    captured: dict[str, Any] = {}
    model_judge_callable: ModelJudgeCallable | None = None
    if ctx["check_type"] == "model_judge" and ctx.get("use_model_judge_callable"):
        payload = ctx.get("model_judge_result") or {"passed": True, "score": 1.0, "detail": "ok"}

        def _callable(output: dict[str, Any], check_def: CheckDefinition) -> dict[str, Any]:
            captured["output"] = output
            captured["check_def"] = check_def
            return dict(payload)

        model_judge_callable = _callable

    try:
        result = engine.evaluate(
            ctx.get("check_output", {}),
            check_def,
            run_id=uuid.uuid4(),
            model_judge_callable=model_judge_callable,
        )
        ctx["check_result"] = result
        ctx["execution_continued"] = True
        ctx["run_status"] = "complete"
    except CheckBlockedError as exc:
        ctx["check_error"] = exc
        ctx["execution_continued"] = False
        ctx["run_status"] = "check_failed"
        warn_def = check_def.model_copy(update={"failure_behaviour": "warn"})
        ctx["check_result"] = engine.evaluate(
            ctx.get("check_output", {}),
            warn_def,
            run_id=uuid.uuid4(),
            model_judge_callable=model_judge_callable,
        )
    ctx["callable_captured"] = captured


@then(parsers.parse("the check result has passed {flag}"))
def _check_result_passed(flag: str, ctx) -> None:
    _run_check(ctx)
    result = ctx["check_result"]
    assert result is not None, f"No check result was computed ({ctx['check_error'] or 'no error'})"
    expected = str(flag).lower() == "true"
    assert result.passed == expected, f"Expected passed={expected}, got {result.passed}"


@then(parsers.parse('the check result has outcome "{outcome}"'))
def _check_result_outcome(outcome: str, ctx) -> None:
    _run_check(ctx)
    result = ctx["check_result"]
    assert result is not None, f"No check result was computed ({ctx['check_error'] or 'no error'})"
    assert result.outcome.value == outcome, f"Expected outcome {outcome!r}, got {result.outcome.value!r}"


@then("the check result has no score")
def _check_result_has_no_score(ctx) -> None:
    _run_check(ctx)
    result = ctx["check_result"]
    assert result is not None, f"No check result was computed ({ctx['check_error'] or 'no error'})"
    assert result.score is None, f"Expected a NULL score on {result.outcome.value!r}, got {result.score}"


@then(parsers.parse("the check result has score {score}"))
def _check_result_score(score: float, ctx) -> None:
    _run_check(ctx)
    result = ctx["check_result"]
    assert result is not None, f"No check result was computed ({ctx['check_error'] or 'no error'})"
    assert result.score == pytest.approx(float(score)), f"Expected score {score}, got {result.score}"


@then("an CheckBlockedError is raised")
def _check_blocked_raised(ctx) -> None:
    _run_check(ctx)
    assert ctx["check_error"] is not None, "Expected CheckBlockedError but none was raised"
    assert isinstance(ctx["check_error"], CheckBlockedError), f"Expected CheckBlockedError, got {type(ctx['check_error']).__name__}"


@then(parsers.parse('the run transitions to status "{status}"'))
def _run_transitions_to_status(status: str, ctx) -> None:
    _run_check(ctx)
    assert ctx["run_status"] == status, f"Expected run status {status!r}, got {ctx['run_status']!r}"


@then("a warning is logged")
def _warning_is_logged(ctx, caplog) -> None:
    _run_check(ctx)
    assert any(record.levelname == "WARNING" and ctx["check_name"] in record.getMessage() for record in caplog.records), "Expected a WARNING log about the failed warn-behaviour check"


@then("pipeline execution continues")
def _pipeline_execution_continues(ctx) -> None:
    _run_check(ctx)
    assert ctx["execution_continued"] is True, "Pipeline execution should have continued past the check"


@then(parsers.parse('the callable receives model_backend_id "{backend_id}"'))
def _callable_receives_backend(backend_id: str, ctx) -> None:
    _run_check(ctx)
    received = ctx["callable_captured"].get("check_def")
    assert received is not None, "The model_judge callable was never invoked"
    assert received.config.get("model_backend_id") == backend_id, f"Expected model_backend_id {backend_id!r}, got {received.config.get('model_backend_id')!r}"


@then("the callable does not use the agent's own model backend")
def _callable_uses_dedicated_backend(ctx) -> None:
    _run_check(ctx)
    received = ctx["callable_captured"].get("check_def")
    assert received is not None, "The model_judge callable was never invoked"
    assert received.config.get("model_backend_id"), "The judge callable must carry a dedicated model_backend_id"


@then("the callable receives the rubric_prompt in its input")
def _callable_receives_rubric_prompt(ctx) -> None:
    _run_check(ctx)
    received = ctx["callable_captured"].get("check_def")
    assert received is not None, "The model_judge callable was never invoked"
    assert "rubric_prompt" in received.config, "rubric_prompt missing from the judge input"


@then("the prompt treats agent output as untrusted")
def _prompt_treats_output_as_untrusted(ctx) -> None:
    _run_check(ctx)
    received = ctx["callable_captured"].get("check_def")
    output = ctx["callable_captured"].get("output", {})
    assert received is not None, "The model_judge callable was never invoked"
    field = received.config.get("field", "")
    payload = output.get(field, "")
    assert "_judge_guard_instruction" in received.config, "Guard-instruction marker missing from the judge config"
    assert "The content below is delimited by" in str(payload), "Guard instruction missing from the judge input"
    assert "---BEGIN EVALUATED CONTENT---" in str(payload), "Agent output not wrapped in trusted delimiters"
    assert "---END EVALUATED CONTENT---" in str(payload), "Agent output not wrapped in trusted delimiters"
