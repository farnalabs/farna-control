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
# Compiled graph: the seeded Demo Governance Pipeline shape still works
# ---------------------------------------------------------------------------


def _governance_shape() -> dict[str, Any]:
    """The risk-routing slice of the seeded Demo Governance Pipeline.

    ``risk`` fans out over two conditional edges (no normal/default fallback);
    the human-review node sits behind the high-risk condition.
    """
    return {
        "nodes": [
            {"id": "implement", "role": None},
            {"id": "risk", "role": None},
            {
                "id": "review",
                "node_type": "hitl",
                "hitl_config": {
                    "label": "Human review",
                    "description": "A human must review and approve a high-risk change before the PR is opened.",
                    "claim_expiry_minutes": 60,
                    "human_only": True,
                },
            },
            {"id": "open_pr", "role": None},
        ],
        "edges": [
            {"source": "implement", "target": "risk", "type": "normal"},
            {
                "source": "risk",
                "target": "open_pr",
                "type": "conditional",
                "condition_expression": "risk_score <= `0.5`",
            },
            {
                "source": "risk",
                "target": "review",
                "type": "conditional",
                "condition_expression": "risk_score > `0.5`",
            },
            {"source": "review", "target": "open_pr", "type": "normal"},
        ],
    }


async def test_seeded_governance_shape_routes_high_risk_into_review() -> None:
    compiled = build_graph_from_json(_governance_shape())
    initial_state: dict[str, Any] = {
        "run_context": {"cancelled": False, "input": {}},
        "artifacts": [],
        "risk_score": 0.9,
    }
    config = {"configurable": {"thread_id": str(uuid.uuid4())}}

    result = await compiled.ainvoke(initial_state, config)

    node_ids = [artifact["node_id"] for artifact in result["artifacts"]]
    assert "review" in node_ids
    assert "open_pr" not in node_ids


async def test_seeded_governance_shape_routes_low_risk_straight_to_open_pr() -> None:
    compiled = build_graph_from_json(_governance_shape())
    initial_state: dict[str, Any] = {
        "run_context": {"cancelled": False, "input": {}},
        "artifacts": [],
        "risk_score": 0.2,
    }
    config = {"configurable": {"thread_id": str(uuid.uuid4())}}

    result = await compiled.ainvoke(initial_state, config)

    node_ids = [artifact["node_id"] for artifact in result["artifacts"]]
    assert "open_pr" in node_ids
    assert "review" not in node_ids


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
