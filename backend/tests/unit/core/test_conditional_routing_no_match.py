"""FAR-2865: a conditional router must fail closed when no route matches.

``_make_conditional_router`` used to return the LAST conditional edge's target
when no condition matched and there was no normal or default fallback. Which
edge is last depends on the order the edges were declared, so an unmatched
condition could silently skip a human review gate. The skip is order-dependent,
not a property of the seeded Demo Governance Pipeline: in that seed's declared
order the last edge is the review edge, so the old fallback routed *to* review;
had the review edge been declared earlier, the same fallback would have skipped
it.

These tests pin the recorded scope decision:

* a matching condition routes exactly as before, whatever the edge order;
* no match plus a normal (unconditional) outgoing target routes to the first
  normal target (a deliberate graph default);
* no match plus an explicit ``default_target`` routes there;
* no match and neither exists raises :class:`NoMatchingConditionError` naming
  the node and its condition expressions — it never returns ``compiled[-1]``;
* a condition referencing an absent state field evaluates false and reaches the
  same fail-closed error, naming the missing field where identifiable.
"""

import uuid
from typing import Any

import pytest

from farna.core.pipeline_engine.graph_cache import (
    NoMatchingConditionError,
    _make_conditional_router,
    build_graph_from_json,
)
from farna.db import seed_demo as seed_demo_module

# The seeded Demo Governance Pipeline's risk node, in the order the seed
# declares it (low-risk edge first, the human-review edge last).
_RISK_OPEN_PR: dict[str, Any] = {
    "condition_expression": "risk_score <= `0.5`",
    "target": "open_pr",
}
_RISK_REVIEW: dict[str, Any] = {
    "condition_expression": "risk_score > `0.5`",
    "target": "review",
}


# ---------------------------------------------------------------------------
# Matched conditions are unaffected by edge order
# ---------------------------------------------------------------------------


def test_match_routes_correctly_when_review_edge_is_last() -> None:
    router = _make_conditional_router([_RISK_OPEN_PR, _RISK_REVIEW], [], None, source="risk")

    assert router({"risk_score": 0.9}) == "review"
    assert router({"risk_score": 0.2}) == "open_pr"


def test_match_routes_correctly_when_review_edge_is_first() -> None:
    router = _make_conditional_router([_RISK_REVIEW, _RISK_OPEN_PR], [], None, source="risk")

    assert router({"risk_score": 0.9}) == "review"
    assert router({"risk_score": 0.2}) == "open_pr"


# ---------------------------------------------------------------------------
# No match, no fallback -> typed error, in BOTH edge orders
# ---------------------------------------------------------------------------


def test_no_match_no_fallback_raises_when_review_edge_is_last() -> None:
    router = _make_conditional_router([_RISK_OPEN_PR, _RISK_REVIEW], [], None, source="risk")

    with pytest.raises(NoMatchingConditionError) as exc_info:
        router({"status": "unknown"})

    message = str(exc_info.value)
    assert exc_info.value.node == "risk"
    # It must never fall back to a target; the last-declared edge was "review".
    assert "`review`" not in message
    assert "`open_pr`" not in message
    assert "risk_score > `0.5`" in message
    assert "risk_score <= `0.5`" in message


def test_no_match_no_fallback_raises_when_review_edge_is_first() -> None:
    router = _make_conditional_router([_RISK_REVIEW, _RISK_OPEN_PR], [], None, source="risk")

    with pytest.raises(NoMatchingConditionError) as exc_info:
        router({"status": "unknown"})

    message = str(exc_info.value)
    assert exc_info.value.node == "risk"
    assert "`review`" not in message
    assert "`open_pr`" not in message


def test_error_conditions_are_listed_in_declaration_order() -> None:
    router = _make_conditional_router([_RISK_REVIEW, _RISK_OPEN_PR], [], None, source="risk")

    with pytest.raises(NoMatchingConditionError) as exc_info:
        router({})

    assert exc_info.value.conditions == ["risk_score > `0.5`", "risk_score <= `0.5`"]


# ---------------------------------------------------------------------------
# The two deliberate fallbacks still route
# ---------------------------------------------------------------------------


def test_normal_target_fallback_still_routes() -> None:
    router = _make_conditional_router([_RISK_REVIEW], ["open_pr"], None, source="risk")

    assert router({"risk_score": 0.2}) == "open_pr"


def test_explicit_default_target_fallback_still_routes() -> None:
    router = _make_conditional_router([_RISK_REVIEW], [], "open_pr", source="risk")

    assert router({"risk_score": 0.2}) == "open_pr"


def test_normal_target_takes_precedence_over_default_target() -> None:
    router = _make_conditional_router([_RISK_REVIEW], ["normal-stop"], "default-stop", source="risk")

    assert router({"risk_score": 0.2}) == "normal-stop"


# ---------------------------------------------------------------------------
# Missing-field conditions reach the same fail-closed error
# ---------------------------------------------------------------------------


def test_missing_field_condition_raises_and_names_the_field() -> None:
    router = _make_conditional_router([_RISK_OPEN_PR, _RISK_REVIEW], [], None, source="risk")

    with pytest.raises(NoMatchingConditionError) as exc_info:
        router({"artifacts": []})

    assert exc_info.value.missing_field == "risk_score"
    assert "risk_score" in str(exc_info.value)


def test_nested_accessor_is_not_reported_as_a_missing_top_level_field() -> None:
    """``artifacts`` is present; only the element lacks ``status``.

    The probe must not claim a top-level field is missing, but the router still
    fails closed because nothing matched.
    """
    conditional = [{"condition_expression": "artifacts[0].status == 'ok'", "target": "done"}]
    router = _make_conditional_router(conditional, [], None, source="checker")

    with pytest.raises(NoMatchingConditionError) as exc_info:
        router({"artifacts": [{"node_id": "prev"}]})

    assert exc_info.value.missing_field is None


def test_wildcard_projection_is_not_reported_as_a_missing_top_level_field() -> None:
    """``artifacts[*].status`` addresses list elements; the root is ``artifacts``."""
    conditional = [{"condition_expression": "artifacts[*].status == 'ok'", "target": "done"}]
    router = _make_conditional_router(conditional, [], None, source="checker")

    with pytest.raises(NoMatchingConditionError) as exc_info:
        router({"artifacts": []})

    assert exc_info.value.missing_field is None


def test_flatten_projection_is_not_reported_as_a_missing_top_level_field() -> None:
    """``artifacts[].passed`` addresses list elements; the root is ``artifacts``."""
    conditional = [{"condition_expression": "artifacts[].passed", "target": "done"}]
    router = _make_conditional_router(conditional, [], None, source="checker")

    with pytest.raises(NoMatchingConditionError) as exc_info:
        router({"artifacts": []})

    assert exc_info.value.missing_field is None


def test_projection_still_reports_a_missing_root_field() -> None:
    """A projection whose root field really is absent must still name it."""
    conditional = [{"condition_expression": "results[*].status == 'ok'", "target": "done"}]
    router = _make_conditional_router(conditional, [], None, source="checker")

    with pytest.raises(NoMatchingConditionError) as exc_info:
        router({"artifacts": []})

    assert exc_info.value.missing_field == "results"


# ---------------------------------------------------------------------------
# Function exprefs and pipes do not leak element-scoped names as root fields
# ---------------------------------------------------------------------------


def test_function_expref_is_not_reported_as_a_missing_top_level_field() -> None:
    """``contains(map(&status, artifacts), 'ok')`` maps over ``artifacts``.

    ``status`` sits inside the ``&status`` expref, which addresses an element of
    ``artifacts`` — never a root state field — so it must not be named missing.
    ``artifacts`` is present, so the probe stays silent while the router still
    fails closed.
    """
    conditional = [{"condition_expression": "contains(map(&status, artifacts), 'ok')", "target": "done"}]
    router = _make_conditional_router(conditional, [], None, source="checker")

    with pytest.raises(NoMatchingConditionError) as exc_info:
        router({"artifacts": [{"status": "done"}]})

    assert exc_info.value.missing_field is None


def test_sort_by_expref_is_not_reported_as_a_missing_top_level_field() -> None:
    """``sort_by(artifacts, &risk)[0]`` sorts elements by their own ``risk`` field."""
    conditional = [{"condition_expression": "sort_by(artifacts, &risk)[0]", "target": "done"}]
    router = _make_conditional_router(conditional, [], None, source="checker")

    with pytest.raises(NoMatchingConditionError) as exc_info:
        router({"artifacts": []})

    assert exc_info.value.missing_field is None


def test_pipe_right_side_is_not_reported_as_a_missing_top_level_field() -> None:
    """``a | b.c`` evaluates ``b.c`` against ``a``; only ``a`` reads the root state."""
    conditional = [{"condition_expression": "a | b.c", "target": "done"}]
    router = _make_conditional_router(conditional, [], None, source="checker")

    with pytest.raises(NoMatchingConditionError) as exc_info:
        router({"a": {}})

    assert exc_info.value.missing_field is None


# ---------------------------------------------------------------------------
# Compiled graph: the seeded Demo Governance Pipeline shape still works
# ---------------------------------------------------------------------------


def _governance_shape() -> dict[str, Any]:
    """The seeded Demo Governance Pipeline's real snapshot ``graph_json`` (FAR-1248).

    Derived from :mod:`farna.db.seed_demo` rather than hand-built so this test
    follows the shipped seed: if its risk routing, edge order or node types
    change, this moves with them instead of asserting against a shape the
    product no longer seeds. Agent ids are omitted (routing does not read them);
    the stub backend runs the agent nodes.
    """
    spec = seed_demo_module._GOVERNANCE_PIPELINE
    nodes = seed_demo_module._graph_nodes(spec, {})
    edges = seed_demo_module._edge_rows(uuid.uuid4(), spec)
    return seed_demo_module._snapshot_graph_json(nodes, edges)


async def test_seeded_governance_shape_routes_high_risk_into_review() -> None:
    compiled = build_graph_from_json(_governance_shape())
    initial_state: dict[str, Any] = {
        "run_context": {"cancelled": False, "input": {}},
        "artifacts": [],
        # The seeded graph routes on ``output.risk_score`` — its risk node writes
        # ``{"output": {"risk_score": ...}}`` — never the bare top-level field.
        "output": {"risk_score": 0.9},
    }
    config = {"configurable": {"thread_id": str(uuid.uuid4())}}

    result = await compiled.ainvoke(initial_state, config)

    # The human-review node is a HITL gate: it pauses the run BEFORE its body
    # executes, so it never produces an artifact. The observable contract for
    # the high-risk route is that the run does NOT fall through to Open PR, and
    # that the seeded conditional edges resolve to ``review``. The pre-seeded
    # ``output`` stands in for the PR Risk Scorer's own model output (the stub
    # agent nodes cannot call a model in this unit context).
    node_ids = [artifact["node_id"] for artifact in result["artifacts"]]
    review_id = str(seed_demo_module.demo_node_id(seed_demo_module.DEMO_PIPELINE_NAME, "review"))
    open_pr_id = str(seed_demo_module.demo_node_id(seed_demo_module.DEMO_PIPELINE_NAME, "open_pr"))
    # ``review`` is a HITL gate: the graph pauses AT that node instead of
    # recording a completed-node artifact, so prove it routed into review from
    # the interrupt's review_id (and that it never reached Open PR).
    interrupts = result.get("__interrupt__") or []
    assert any(review_id in str(getattr(item, "value", item)) for item in interrupts), result
    # FAR-2866: the review node is an agent-less ``hitl`` node, so it runs as a
    # pass-through and emits no artifact of its own. Reaching review is therefore
    # the HITL gate on the review -> open_pr edge engaging, surfaced as an
    # interrupt whose review id is keyed on the review node id (house pattern:
    # test_parallel_branches.py). The PR must not open while the review is pending.
    assert result.get("__interrupt__"), "high risk must pause at the review gate"
    assert open_pr_id not in node_ids
    seeded_risk_edges = [{"condition_expression": edge.condition_expression, "target": edge.target} for edge in seed_demo_module._GOVERNANCE_PIPELINE.edges if edge.source == "risk" and edge.edge_type == "conditional"]
    router = _make_conditional_router(seeded_risk_edges, [], None, source="risk")
    assert router({"output": {"risk_score": 0.9}}) == "review"


async def test_seeded_governance_shape_routes_low_risk_straight_to_open_pr() -> None:
    compiled = build_graph_from_json(_governance_shape())
    initial_state: dict[str, Any] = {
        "run_context": {"cancelled": False, "input": {}},
        "artifacts": [],
        "output": {"risk_score": 0.2},
    }
    config = {"configurable": {"thread_id": str(uuid.uuid4())}}

    result = await compiled.ainvoke(initial_state, config)

    node_ids = [artifact["node_id"] for artifact in result["artifacts"]]
    review_id = str(seed_demo_module.demo_node_id(seed_demo_module.DEMO_PIPELINE_NAME, "review"))
    open_pr_id = str(seed_demo_module.demo_node_id(seed_demo_module.DEMO_PIPELINE_NAME, "open_pr"))
    assert open_pr_id in node_ids
    assert review_id not in node_ids
    # Low risk routes straight to Open PR: the human review gate never engages.
    assert not result.get("__interrupt__")
    assert not result.get("_hitl_reviews")


def _conditional_only_shape(order: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "nodes": [
            {"id": "decider", "role": None},
            {"id": "review", "role": None},
            {"id": "open_pr", "role": None},
        ],
        "edges": [
            {
                "source": "decider",
                "target": edge["target"],
                "type": "conditional",
                "condition_expression": edge["condition_expression"],
            }
            for edge in order
        ],
    }


async def test_compiled_graph_raises_on_unmatched_state_when_review_edge_is_last() -> None:
    compiled = build_graph_from_json(_conditional_only_shape([_RISK_OPEN_PR, _RISK_REVIEW]))
    initial_state: dict[str, Any] = {
        "run_context": {"cancelled": False, "input": {}},
        "artifacts": [],
    }
    config = {"configurable": {"thread_id": str(uuid.uuid4())}}

    with pytest.raises(NoMatchingConditionError) as exc_info:
        await compiled.ainvoke(initial_state, config)

    assert exc_info.value.node == "decider"
    assert exc_info.value.missing_field == "risk_score"


async def test_compiled_graph_raises_on_unmatched_state_when_review_edge_is_first() -> None:
    compiled = build_graph_from_json(_conditional_only_shape([_RISK_REVIEW, _RISK_OPEN_PR]))
    initial_state: dict[str, Any] = {
        "run_context": {"cancelled": False, "input": {}},
        "artifacts": [],
    }
    config = {"configurable": {"thread_id": str(uuid.uuid4())}}

    with pytest.raises(NoMatchingConditionError):
        await compiled.ainvoke(initial_state, config)
