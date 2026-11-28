"""Unit tests for graph_cache HITL graph building.

Only tests unique to the HITL code path live here. Tests that are pure
graph-cache logic (empty nodes, cycle detection, cache/evict) are in
test_graph_cache.py to avoid duplication.

FAR-2866 adds the agent-less HITL node's single-pause rule: a ``hitl`` node
with no agent and no connector must let its compiled edge gate be the ONE
pause, not also interrupt as a manual node under its own id.
"""

import copy
from typing import Any
from unittest.mock import MagicMock, patch

from langgraph.checkpoint.memory import InMemorySaver

from farna.core.pipeline_engine.graph_cache import build_graph_from_json

_HITL_CONFIG: dict[str, Any] = {
    "label": "Human review",
    "description": "A human must approve the change before it proceeds.",
    "claim_expiry_minutes": 60,
    "human_only": True,
}


def test_build_graph_with_nodes_succeeds() -> None:
    graph_json = {
        "nodes": [
            {"id": "node-a", "role": "context_setter"},
            {"id": "node-b", "role": None},
        ],
        "edges": [
            {"source": "node-a", "target": "node-b"},
        ],
    }

    with patch("farna.core.pipeline_engine.graph_cache.make_node_fn") as mock_make:
        mock_make.return_value = MagicMock()
        compiled = build_graph_from_json(graph_json)
        assert compiled is not None

    assert mock_make.call_count == 2


def _stub_agent_node(node_def: dict[str, Any], **_kwargs: Any) -> Any:
    """Stand-in for an agent node: writes nothing, so the HITL path is what pauses."""

    async def _fn(state: dict[str, Any]) -> dict[str, Any]:
        return {}

    return _fn


async def _run_with_stub_agents(graph_json: dict[str, Any], *, thread_id: str) -> tuple[Any, ...]:
    """Build *graph_json* with stubbed agent nodes and run it with a checkpointer.

    Returns the LangGraph ``__interrupt__`` tuple (empty when the run did not
    pause). ``make_node_fn`` is patched because the agent nodes have no model
    backend in these synthetic graphs.
    """
    with patch("farna.core.pipeline_engine.graph_cache.make_node_fn", new=_stub_agent_node):
        compiled = build_graph_from_json(copy.deepcopy(graph_json))
    compiled.checkpointer = InMemorySaver()
    result = await compiled.ainvoke({}, {"configurable": {"thread_id": thread_id}})
    return tuple(result.get("__interrupt__") or ())


async def test_agentless_hitl_node_pauses_once_at_the_edge_gate() -> None:
    """A ``hitl`` node with no agent pauses ONCE, at its edge gate (FAR-2866).

    Closes the double-pause regression: before the fix the first interrupt was
    the manual node body under the node id (``review``), and resuming it raised
    a second interrupt at ``hitl_review_review_finish``.
    """
    graph_json: dict[str, Any] = {
        "nodes": [
            {"id": "audit", "node_type": "agent", "agent_id": "a1"},
            {"id": "review", "node_type": "hitl", "hitl_config": dict(_HITL_CONFIG)},
            {"id": "finish", "node_type": "agent", "agent_id": "a2"},
        ],
        "edges": [
            {"source": "audit", "target": "review", "type": "normal"},
            {"source": "review", "target": "finish", "type": "normal"},
        ],
    }

    interrupts = await _run_with_stub_agents(graph_json, thread_id="agentless-single-pause")

    assert len(interrupts) == 1
    assert interrupts[0].value["review_id"] == "hitl_review_review_finish"


async def test_agentless_hitl_node_without_an_edge_gate_keeps_its_manual_pause() -> None:
    """With no outgoing normal edge there is no gate, so the node must still pause.

    The single-pause rule removes only the DUPLICATE pause. A ``hitl`` node
    whose pause would otherwise be compiled nowhere keeps its manual body.
    """
    graph_json: dict[str, Any] = {
        "nodes": [
            {"id": "review", "node_type": "hitl", "hitl_config": dict(_HITL_CONFIG)},
        ],
        "edges": [],
    }

    interrupts = await _run_with_stub_agents(graph_json, thread_id="agentless-no-edge")

    assert len(interrupts) == 1
    assert interrupts[0].value["review_id"] == "review"


async def test_hitl_node_with_an_agent_is_still_gated() -> None:
    """An agent-backed ``hitl`` node runs its agent and still pauses at the edge gate.

    The single-pause rule must not disable HITL gating for agent nodes.
    """
    graph_json: dict[str, Any] = {
        "nodes": [
            {"id": "review", "node_type": "hitl", "agent_id": "a1", "hitl_config": dict(_HITL_CONFIG)},
            {"id": "finish", "node_type": "agent", "agent_id": "a2"},
        ],
        "edges": [
            {"source": "review", "target": "finish", "type": "normal"},
        ],
    }

    interrupts = await _run_with_stub_agents(graph_json, thread_id="agent-backed-hitl")

    assert len(interrupts) == 1
    assert interrupts[0].value["review_id"] == "hitl_review_review_finish"
