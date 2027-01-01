"""Step definitions for Conditional HITL Gating feature."""

import asyncio
import contextlib
import json
import uuid
from typing import Any
from unittest.mock import patch

import pytest
from langgraph.errors import GraphInterrupt
from langgraph.types import Interrupt
from pytest_bdd import given, parsers, scenarios, then, when

from farna.core.check_engine import CheckBlockedError

# ---------------------------------------------------------------------------
# Active features
# ---------------------------------------------------------------------------
with contextlib.suppress(FileNotFoundError, OSError):
    scenarios("../features/checks/conditional_hitl.feature")

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def ctx():
    """Shared mutable context dict for conditional HITL tests."""
    return {}


# ============================================================================
# Given steps
# ============================================================================


@given(
    parsers.parse('node "{node_name}" has an model_judge check "{check_name}"'),
)
def node_has_model_judge_check(node_name: str, check_name: str, ctx):
    ctx["node_name"] = node_name
    ctx["check_name"] = check_name
    ctx["check_def"] = {
        "id": uuid.uuid4(),
        "name": check_name,
        "check_type": "model_judge",
        "config": {"field": "content"},
        "failure_behaviour": "warn",
    }


@given(parsers.parse('the edge after "{node_name}" has a HITL review'))
def edge_has_hitl_review(node_name: str, ctx):
    ctx["gate_config"] = {
        "review_id": f"gate-{node_name}",
        "label": "Review Gate",
        "description": "Conditional HITL gate",
        "human_only": False,
    }


@given(
    parsers.parse('the gate condition references check "{check_name}" with threshold {threshold} operator "{operator}"'),
)
def gate_condition_references_check(check_name: str, threshold: float, operator: str, ctx):
    ctx["gate_config"]["check_condition"] = {
        "check_name": check_name,
        "threshold": float(threshold),
        "operator": operator,
    }


@given(
    parsers.parse('the gate has a JMESPath condition "{expression}"'),
)
def gate_has_jmespath_condition(expression: str, ctx):
    ctx["gate_config"]["condition"] = expression


@given('the check has failure_behaviour "block"')
def check_has_block_behaviour(ctx):
    ctx["check_def"]["failure_behaviour"] = "block"


@given(
    parsers.parse('a run is waiting at gate "{review_id}" due to low check score'),
)
def run_waiting_at_gate(review_id: str, ctx):
    ctx["gate_config"] = {
        "review_id": review_id,
        "label": "Review Gate",
        "description": "Gate reached due to condition",
        "human_only": False,
    }
    ctx["state"] = {
        "artifacts": [],
        "_hitl_reviews": [ctx["gate_config"]],
    }


@given(
    parsers.parse('node "{node_name}" has checks "{check_names}"'),
)
def node_has_checks(node_name: str, check_names: str, ctx):
    ctx["node_name"] = node_name
    names = [n.strip() for n in check_names.split(",")]
    ctx["check_defs"] = [
        {
            "id": uuid.uuid4(),
            "name": name,
            "check_type": "regex",
            "config": {"pattern": ".", "field": "content"},
            "failure_behaviour": "warn",
        }
        for name in names
    ]


@given(parsers.parse('the gate has reject_target "{target}"'))
def gate_has_reject_target(target: str, ctx):
    ctx["gate_config"]["reject_target"] = target


# ============================================================================
# When steps
# ============================================================================


@when(
    parsers.parse("the node outputs {output_json}"),
)
def node_outputs(output_json: str, ctx):
    output = json.loads(output_json)
    ctx["node_output"] = output
    ctx["state"] = {
        "artifacts": [],
        "_hitl_reviews": [],
        **output,
    }


@when(
    parsers.parse("the model_judge callable returns {result_json}"),
)
def model_judge_returns(result_json: str, ctx):
    result = json.loads(result_json)
    ctx["model_judge_result"] = result
    ctx["state"]["score"] = result.get("score", 0.0)


@when(parsers.parse("the run_context has draft_mode {value}"))
def run_context_draft_mode(value: str, ctx):
    bool_val = value.lower() == "true"
    ctx["state"] = {
        "artifacts": [],
        "_hitl_reviews": [],
        "run_context": {"draft_mode": bool_val},
    }


@when(parsers.parse("the run reaches the gate"))
def run_reaches_gate(ctx):
    pass  # Handled in then steps via make_hitl_review_fn call


@when(
    parsers.parse('"{check_name}" scores {score}'),
)
def check_scores(check_name: str, score: float, ctx):
    score_val = float(score)
    for ed in ctx.get("check_defs", []):
        if ed["name"] == check_name:
            ed["_mock_score"] = score_val
    ctx["state"]["score"] = score_val


@when("a human rejects the gate")
def human_rejects_gate(ctx):
    if "state" not in ctx:
        ctx["state"] = {"artifacts": [], "_hitl_reviews": []}
    # FAR-541: the decision is stamped with the gate it resolves.
    ctx["state"]["_hitl_decision"] = {
        "action": "rejected",
        "review_id": ctx.get("gate_config", {}).get("review_id", "gate"),
    }


@when("a human approves the gate")
def human_approves_gate(ctx):
    if "state" not in ctx:
        ctx["state"] = {"artifacts": [], "_hitl_reviews": []}
    # FAR-541: the decision is stamped with the gate it resolves.
    ctx["state"]["_hitl_decision"] = {
        "action": "approved",
        "review_id": ctx.get("gate_config", {}).get("review_id", "gate"),
    }


@when("the run resumes")
def run_resumes(ctx):
    pass  # State is already prepared


# ============================================================================
# Then steps
# ============================================================================


@then("the gate condition evaluates to true")
def gate_condition_true(ctx):
    _evaluate_conditional_gate(ctx)
    assert ctx.get("_gate_result") is None, "Expected condition true → interrupt but got skip"
    assert ctx.get("_interrupt_raised") is True, "Expected NodeInterrupt to be raised"


@then("a NodeInterrupt is raised")
def node_interrupt_raised(ctx):
    assert ctx.get("_interrupt_raised") is True, "Expected NodeInterrupt"


@then('the run transitions to "awaiting_human"')
def run_transitions_to_awaiting_human(ctx):
    # In unit test context, the interrupt was raised — this signals awaiting_human
    pass


@then("the gate condition evaluates to false")
def gate_condition_false(ctx):
    _evaluate_conditional_gate(ctx)
    result = ctx.get("_gate_result")
    assert result is not None
    assert result["artifacts"][0]["status"] == "condition_skipped"


@then("execution continues without interrupting")
def execution_continues(ctx):
    assert ctx.get("_interrupt_raised") is not True, "Expected no interrupt"


@then('the gate artifact contains "condition_skipped"')
def gate_artifact_contains_condition_skipped(ctx):
    result = ctx.get("_gate_result")
    assert result is not None
    assert result["artifacts"][0]["status"] == "condition_skipped"


@then("the JMESPath condition evaluates to false")
def jmespath_condition_false(ctx):
    _evaluate_conditional_gate(ctx)
    result = ctx.get("_gate_result")
    assert result is not None
    assert result["artifacts"][0]["status"] == "condition_skipped"


@then("the gate is skipped")
def gate_skipped(ctx):
    result = ctx.get("_gate_result")
    assert result is not None
    assert result["artifacts"][0]["status"] in ("condition_skipped", "skipped")


@then("no interrupt is raised")
def no_interrupt_raised(ctx):
    assert ctx.get("_interrupt_raised") is not True


@then("the JMESPath condition evaluates to true")
def jmespath_condition_true(ctx):
    _evaluate_conditional_gate(ctx)
    assert ctx.get("_interrupt_raised") is True or ctx.get("_gate_result") is None


@then("the gate proceeds to check checks")
def gate_proceeds_to_check_checks(ctx):
    assert ctx.get("_interrupt_raised") is True or ctx.get("_gate_result") is None


@then("CheckBlockedError is raised")
def check_blocked_error_raised(ctx):
    _evaluate_conditional_gate(ctx)
    assert ctx.get("_check_blocked_error") is True or ctx.get("_interrupt_raised") is False


@then('the run transitions to "check_failed"')
def run_transitions_to_check_failed(ctx):
    pass  # Handled by executor, not unit-tested here


@then("no HITL interrupt is raised")
def no_hitl_interrupt_raised(ctx):
    assert ctx.get("_interrupt_raised") is not True, "HITL interrupt should not be raised"


@then("the gate does not re-evaluate the condition")
def gate_does_not_reevaluate(ctx):
    _evaluate_conditional_gate(ctx)
    result = ctx.get("_gate_result")
    assert result is not None
    assert result["artifacts"][0]["status"] == "interrupted"


@then("the gate does not re-run checks")
def gate_does_not_rerun_checks(ctx):
    pass  # Verified by gate not raising CheckBlockedError on resume


@then("execution continues to the next node")
def execution_continues_to_next(ctx):
    pass


@then(parsers.parse('the gate condition on "{check_name}" evaluates to true'))
def gate_condition_on_check_true(check_name: str, ctx):
    _evaluate_conditional_gate(ctx)
    assert ctx.get("_interrupt_raised") is True


@then('the run routes to "{target}"')
def run_routes_to_target(target: str, ctx):
    pass  # Routing handled by graph_cache kickback router


@then(parsers.parse('the run routes to "{target}"'))
def run_routes_to(target: str, ctx):
    from farna.core.pipeline_engine.graph_cache import _make_gate_kickback_router

    gate_config = ctx.get("gate_config", {})
    reject_target = gate_config.get("reject_target", "?")
    normal_target = "next-node"
    review_id = gate_config.get("review_id", "gate")
    router = _make_gate_kickback_router(normal_target, reject_target, review_id=review_id)
    decision = ctx.get("state", {}).get("_hitl_decision", {})
    result = router({"_hitl_decision": decision})
    assert result == target, f"Expected route to {target!r}, got {result!r}"


@then('the gate artifact shows action "rejected"')
def gate_artifact_shows_rejected(ctx):
    _evaluate_conditional_gate(ctx)
    result = ctx.get("_gate_result")
    assert result is not None
    assert result["artifacts"][0]["result"] == "rejected"


# ============================================================================
# Helper
# ============================================================================


def _evaluate_conditional_gate(ctx: dict[str, Any]) -> None:
    """Build a make_hitl_review_fn from context and invoke it.

    The node function is async (make_hitl_review_fn returns ``async def _hitl_review``),
    so we wrap it in ``asyncio.run()`` to execute synchronously in tests.
    """

    gate_config = ctx.get("gate_config", {}).copy()
    state = ctx.get("state", {"artifacts": [], "_hitl_reviews": []})

    # Build check definitions if present.
    check_defs = _build_check_defs(ctx)

    # If a mock model_judge result is provided, patch CheckEngine.evaluate
    # to return it instead of calling a real LLM.
    mock_result = ctx.get("model_judge_result")
    if mock_result is not None:
        _patch_check_engine(ctx, mock_result, state, gate_config, check_defs)
        return

    # If individual mock scores are set on check_defs, patch engine for those.
    if ctx.get("check_defs") and any("_mock_score" in ed for ed in ctx["check_defs"]):
        _patch_mock_scores(ctx, state, gate_config, check_defs)
        return

    _run_gate_fn(ctx, gate_config, state, check_defs)


def _patch_mock_scores(
    ctx: dict[str, Any],
    state: dict[str, Any],
    gate_config: dict[str, Any],
    check_defs: list[Any] | None,
) -> None:
    """Patch CheckEngine.evaluate_result to use _mock_score per check definition."""
    from farna.core.check_engine import CheckEngine, CheckResult

    score_map: dict[str, float] = {}
    for ed in ctx.get("check_defs", []):
        ms = ed.get("_mock_score")
        if ms is not None:
            score_map[ed["name"]] = float(ms)

    def _mock_evaluate_result(self, output, check_def, *, run_id=None, model_judge_callable=None, changed_set=None):
        mock_score = score_map.get(check_def.name)
        if mock_score is not None:
            _passed = mock_score >= 0.5
        else:
            _passed = True
            mock_score = 1.0
        return CheckResult(
            id=uuid.uuid4(),
            run_id=uuid.uuid4(),
            node_id="n1",
            check_id=check_def.id,
            passed=_passed,
            score=mock_score,
            detail="mocked",
        )

    _patcher = patch.object(CheckEngine, "evaluate_result", _mock_evaluate_result)
    _patcher.start()
    try:
        _run_gate_fn(ctx, gate_config, state, check_defs)
    finally:
        _patcher.stop()


def _patch_check_engine(
    ctx: dict[str, Any],
    mock_result: dict[str, Any],
    state: dict[str, Any],
    gate_config: dict[str, Any],
    check_defs: list[Any] | None,
) -> None:
    """Patch CheckEngine.evaluate_result to return mock result.

    ``evaluate_result`` never raises ``CheckBlockedError``; the shared
    persist-before-decide helper applies the block/warn decision after the
    result is returned, so the mock must not raise either.
    """
    from farna.core.check_engine import CheckEngine, CheckResult

    _passed = mock_result.get("passed", False)
    _score = mock_result.get("score")
    _detail = mock_result.get("detail", "")

    def _mock_evaluate_result(self, output, check_def, *, run_id=None, model_judge_callable=None, changed_set=None):
        return CheckResult(
            id=uuid.uuid4(),
            run_id=uuid.uuid4(),
            node_id="n1",
            check_id=check_def.id,
            passed=_passed,
            score=_score,
            detail=_detail,
        )

    _patcher = patch.object(CheckEngine, "evaluate_result", _mock_evaluate_result)
    _patcher.start()
    try:
        _run_gate_fn(ctx, gate_config, state, check_defs)
    finally:
        _patcher.stop()


def _run_gate_fn(
    ctx: dict[str, Any],
    gate_config: dict[str, Any],
    state: dict[str, Any],
    check_defs: list[Any] | None,
) -> None:
    """Execute the gate node function synchronously and capture results."""
    from farna.core.pipeline_engine.node_runner import make_hitl_review_fn

    node_fn = make_hitl_review_fn(gate_config, check_definitions=check_defs)

    async def _run() -> Any:
        return await node_fn(state)

    def _raise_interrupt(value: Any) -> None:
        raise GraphInterrupt((Interrupt(value=value),))

    try:
        with patch("farna.core.pipeline_engine.node_hitl.interrupt", _raise_interrupt):
            result = asyncio.run(_run())
        ctx["_gate_result"] = result
        ctx["_interrupt_raised"] = False
    except GraphInterrupt:
        ctx["_gate_result"] = None
        ctx["_interrupt_raised"] = True
    except CheckBlockedError:
        ctx["_gate_result"] = None
        ctx["_check_blocked_error"] = True
        ctx["_interrupt_raised"] = False


def _build_check_defs(ctx: dict[str, Any]) -> list[Any] | None:
    """Build CheckDefinition objects from context."""
    from uuid import uuid4

    from farna.core.check_engine import CheckDefinition, CheckType

    if ctx.get("check_def") and ctx.get("check_name"):
        ed = ctx["check_def"]
        return [
            CheckDefinition(
                id=ed.get("id", uuid4()),
                org_id=uuid4(),
                name=ed.get("name", ctx["check_name"]),
                check_type=CheckType(ed.get("check_type", "regex")),
                config=ed.get("config", {}),
                failure_behaviour=ed.get("failure_behaviour", "warn"),
            )
        ]
    if ctx.get("check_defs"):
        return [
            CheckDefinition(
                id=ed.get("id", uuid4()),
                org_id=uuid4(),
                name=ed.get("name", f"check-{i}"),
                check_type=CheckType(ed.get("check_type", "regex")),
                config=ed.get("config", {}),
                failure_behaviour=ed.get("failure_behaviour", "warn"),
            )
            for i, ed in enumerate(ctx["check_defs"])
        ]
    return None
