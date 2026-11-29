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


async def _compile_with_stub_agents(graph_json: dict[str, Any]) -> Any:
    """Build a synthetic graph with agent nodes replaced by no-op stubs."""
    with patch("farna.core.pipeline_engine.graph_cache.make_node_fn", new=_stub_agent_node):
        compiled = build_graph_from_json(copy.deepcopy(graph_json))
    compiled.checkpointer = InMemorySaver()
    return compiled


async def _run_with_stub_agents(graph_json: dict[str, Any], *, thread_id: str) -> tuple[Any, ...]:
    """Build *graph_json* with stubbed agent nodes and run it with a checkpointer.

    Returns the LangGraph ``__interrupt__`` tuple (empty when the run did not
    pause). ``make_node_fn`` is patched because the agent nodes have no model
    backend in these synthetic graphs.
    """
    compiled = await _compile_with_stub_agents(graph_json)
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


_MANUAL_PROMPT = "Record the human decision and supporting note."
_OUTPUT_SCHEMA_ID = "decision-schema"
_OUTPUT_SCHEMA_JSON: dict[str, Any] = {
    "type": "object",
    "properties": {"decision": {"type": "string"}},
}


def _hitl_node_with_manual_output() -> dict[str, Any]:
    """An agent-less HITL node that ALSO declares manual output collection."""
    return {
        "id": "review",
        "node_type": "hitl",
        "hitl_config": dict(_HITL_CONFIG),
        "manual_prompt": _MANUAL_PROMPT,
        "output_schema_id": _OUTPUT_SCHEMA_ID,
        "output_schema_json": dict(_OUTPUT_SCHEMA_JSON),
    }


async def test_edge_gate_hitl_node_does_not_collect_manual_output() -> None:
    """A HITL node with an edge gate is a GATE ONLY (FAR-2892).

    ``manual_prompt`` and ``output_schema_id`` on the node do NOT apply when the
    node's outgoing normal edge compiles the pause: the compiled body passes
    through (no manual pause under the node id), so there is exactly one
    interrupt -- the edge gate -- and it carries none of the manual-node
    payload. The old double-pause behaviour fails this on the first interrupt
    (it landed under ``review`` with ``manual``/``output_schema_id`` set), and a
    node-level output collector would surface the schema on the interrupt.
    """
    graph_json: dict[str, Any] = {
        "nodes": [
            {"id": "audit", "node_type": "agent", "agent_id": "a1"},
            _hitl_node_with_manual_output(),
            {"id": "finish", "node_type": "agent", "agent_id": "a2"},
        ],
        "edges": [
            {"source": "audit", "target": "review", "type": "normal"},
            {"source": "review", "target": "finish", "type": "normal"},
        ],
    }

    compiled = await _compile_with_stub_agents(graph_json)
    result = await compiled.ainvoke({}, {"configurable": {"thread_id": "edge-gate-gate-only"}})
    interrupts = tuple(result.get("__interrupt__") or ())

    assert len(interrupts) == 1
    assert interrupts[0].value["review_id"] == "hitl_review_review_finish"
    # No node-level manual pause payload: the gate is the only pause.
    assert "manual" not in interrupts[0].value
    assert "output_schema_id" not in interrupts[0].value
    # No node-level output collector ran: nothing awaits human input under the
    # node id, and the node wrote no artifact.
    awaiting = [a for a in (result.get("artifacts") or []) if a.get("node_id") == "review"]
    assert not awaiting


async def test_hitl_node_without_an_edge_gate_still_collects_manual_output() -> None:
    """Converse of the gate-only rule (FAR-2892).

    With no outgoing normal edge there is no edge gate, so the node keeps its
    manual body: one pause under the node id, carrying the prompt and output
    schema, and the human output is collected on resume.
    """
    graph_json: dict[str, Any] = {
        "nodes": [_hitl_node_with_manual_output()],
        "edges": [],
    }

    compiled = await _compile_with_stub_agents(graph_json)
    config = {"configurable": {"thread_id": "no-edge-manual-output"}}
    result = await compiled.ainvoke({}, config)
    interrupts = tuple(result.get("__interrupt__") or ())

    assert len(interrupts) == 1
    assert interrupts[0].value["review_id"] == "review"
    assert interrupts[0].value["manual"] is True
    assert interrupts[0].value["prompt"] == _MANUAL_PROMPT
    assert interrupts[0].value["output_schema_id"] == _OUTPUT_SCHEMA_ID

    human_output = {"decision": "approve"}
    await compiled.aupdate_state(
        config,
        {"_hitl_decision": {"review_id": "review", "output": human_output}},
    )
    final = await compiled.ainvoke(None, config)

    completed = [a for a in (final.get("artifacts") or []) if a.get("node_id") == "review" and a.get("status") == "completed"]
    assert len(completed) == 1
    assert completed[0]["human_output"] == human_output
    assert final["manual_output"] == human_output
