"""FAR-1694: post-node escalation commit keeps resume from re-executing the node.

Pins the real LangGraph contract the checkpoint commit relies on:

* ``compiled.aupdate_state(config, update, as_node=<completed node>)`` commits
  the node's returned state update and advances the checkpoint ``next`` to the
  node's successors, so a resume continues at the NEXT node and does not run
  the completed node again.
* The production resume path also injects ``_hitl_decision`` via an
  ``aupdate_state`` call WITHOUT ``as_node``, which LangGraph resolves from
  ``versions_seen`` back to the completed node and rewinds ``next``. The stream
  driver replays the completed node from the state marker so the resumed run
  still starts at the successor (no fresh sandbox / duplicate side effects).
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Annotated, Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, StateGraph

from farna.core.check_engine.policy_gate_escalation import PolicyGateEscalationRequiredError
from farna.core.pipeline_engine.executor import PipelineExecutor
from farna.core.pipeline_engine.executor_parts.streaming import _POST_NODE_ESCALATION_COMPLETED_NODE_KEY
from farna.core.pipeline_engine.executor_parts.support import _CheckStreamInputs
from farna.core.pipeline_engine.graph_cache import _pipeline_state_reducer

_RUN_ID = uuid.UUID("66666666-7777-8888-9999-aaaaaaaaaaaa")
_GATE_ID = uuid.UUID("bbbbbbbb-cccc-dddd-eeee-ffffffffffff")
_CHECK_ID = uuid.UUID("12345678-1234-5678-1234-567812345678")


def _build_graph(runs: list[str]) -> Any:
    """Minimal two-node graph whose state uses the production reducer."""

    async def n1(state: dict[str, Any]) -> dict[str, Any]:
        runs.append("n1")
        return {"x": 1, "artifacts": ["n1"]}

    async def n2(state: dict[str, Any]) -> dict[str, Any]:
        runs.append("n2")
        return {"y": state.get("x", 0) + 1}

    schema = Annotated[dict[str, Any], _pipeline_state_reducer]
    graph: StateGraph[Any] = StateGraph(schema)
    graph.add_node("n1", n1)
    graph.add_node("n2", n2)
    graph.add_edge(START, "n1")
    graph.add_edge("n1", "n2")
    graph.add_edge("n2", END)
    return graph.compile(checkpointer=InMemorySaver())


async def _break_at_chain_end_n1(compiled: Any, config: dict[str, Any]) -> None:
    async for event in compiled.astream_events({"x": 0, "artifacts": []}, config, version="v2"):
        if event["event"] == "on_chain_end" and event["name"] == "n1":
            return


@pytest.mark.asyncio
async def test_aupdate_state_as_completed_node_resumes_at_successor_without_rerun() -> None:
    runs: list[str] = []
    compiled = _build_graph(runs)
    config = {"configurable": {"thread_id": "t-roundtrip"}}

    await _break_at_chain_end_n1(compiled, config)
    assert runs == ["n1"]

    await compiled.aupdate_state(config, {"x": 1, "artifacts": ["n1"]}, as_node="n1")
    committed = await compiled.aget_state(config)
    assert committed.next == ("n2",)

    async for _event in compiled.astream_events(None, config, version="v2"):
        pass

    assert runs == ["n1", "n2"]
    final = await compiled.aget_state(config)
    assert final.values["x"] == 1
    assert final.values["y"] == 2
    assert final.values["artifacts"] == ["n1"]


def _streaming_executor() -> PipelineExecutor:
    executor = PipelineExecutor(MagicMock())
    executor._otel_bridge = MagicMock()
    executor._otel_bridge.start_run_root.return_value = None
    executor._otel_bridge.span_id_for_run.return_value = None
    return executor


@pytest.mark.asyncio
async def test_post_node_escalation_commit_survives_resume_state_update() -> None:
    runs: list[str] = []
    compiled = _build_graph(runs)
    config = {"configurable": {"thread_id": "t-escalation"}}
    executor = _streaming_executor()
    executor._intercept_node_output_and_run_checks = AsyncMock(  # type: ignore[method-assign]
        side_effect=PolicyGateEscalationRequiredError(
            node_id="n1",
            policy_gate_id=str(_GATE_ID),
            check_id=str(_CHECK_ID),
            check_name="esc-check",
            check_result_id="result-1",
            detail="pattern did not match",
        )
    )
    executor._handle_graph_interrupt = AsyncMock(return_value=("awaiting_human", None, None, None))  # type: ignore[method-assign]
    broker = MagicMock()
    broker.is_closed = False

    from farna.core.pipeline_engine.check_persist_order import CheckDefDTO

    check_def = CheckDefDTO(
        id=_CHECK_ID,
        org_id=uuid.uuid4(),
        node_id="n1",
        name="esc-check",
        check_type="regex",
        config={"pattern": "MISS", "field": "body"},
        failure_behaviour="escalate",
        policy_gate_id=_GATE_ID,
        policy_gate_version=1,
        policy_gate_node_id=_GATE_ID,
    )

    outcome = await executor._stream_graph(
        compiled,
        {"x": 0, "artifacts": []},
        config,
        {"n1", "n2"},
        broker,
        _RUN_ID,
        completed_node_outputs={},
        check_inputs=_CheckStreamInputs(definitions_by_node={"n1": [check_def]}),
    )

    assert outcome[0] == "awaiting_human"
    assert runs == ["n1"]
    committed = await compiled.aget_state(config)
    assert committed.values["x"] == 1
    assert committed.values["artifacts"] == ["n1"]
    assert committed.values[_POST_NODE_ESCALATION_COMPLETED_NODE_KEY] == "n1"
    assert committed.next == ("n2",)

    # Mirrors _resume_stream_and_handle_errors: an aupdate_state WITHOUT
    # as_node, which LangGraph resolves from versions_seen back to the
    # completed node and which rewinds next onto it.
    await compiled.aupdate_state(
        config,
        {
            "_hitl_decision": {"action": "approved", "review_id": "policy_gate_escalation_post_n1_x"},
            "_claim_lease": "tok",
            "_policy_gate_escalation_exemptions": [{"kind": "policy_gate", "node_id": "n1"}],
        },
    )
    rewound = await compiled.aget_state(config)
    assert rewound.next == ("n1",)

    resumed = await executor._stream_graph(
        compiled,
        None,
        config,
        {"n1", "n2"},
        broker,
        _RUN_ID,
        completed_node_outputs={},
    )

    assert resumed[0] == "complete"
    assert runs == ["n1", "n2"]
    final = await compiled.aget_state(config)
    assert final.values["x"] == 1
    assert final.values["y"] == 2
    assert final.values["artifacts"] == ["n1"]
    assert final.values[_POST_NODE_ESCALATION_COMPLETED_NODE_KEY] is None


@pytest.mark.asyncio
async def test_restore_post_node_checkpoint_next_noop_without_callable_aget_state() -> None:
    executor = _streaming_executor()

    assert await executor._restore_post_node_checkpoint_next(object(), {}) is None
    assert await executor._restore_post_node_checkpoint_next(SimpleNamespace(aget_state="not-callable"), {}) is None


@pytest.mark.asyncio
async def test_resume_without_post_node_marker_keeps_saved_next() -> None:
    runs: list[str] = []
    compiled = _build_graph(runs)
    config = {"configurable": {"thread_id": "t-plain-resume"}}
    executor = _streaming_executor()
    broker = MagicMock()
    broker.is_closed = False

    await _break_at_chain_end_n1(compiled, config)
    await compiled.aupdate_state(config, {"x": 1, "artifacts": ["n1"]}, as_node="n1")

    outcome = await executor._stream_graph(
        compiled,
        None,
        config,
        {"n1", "n2"},
        broker,
        _RUN_ID,
        completed_node_outputs={},
    )

    assert outcome[0] == "complete"
    assert runs == ["n1", "n2"]
    final = await compiled.aget_state(config)
    assert final.values["y"] == 2
    assert final.values["artifacts"] == ["n1"]
