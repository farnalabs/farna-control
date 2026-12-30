"""FAR-3701 / ADR 078: blocking checks compile as inserted check-barrier gates.

A node-scoped check with ``failure_behaviour='block'`` and no HITL gate must be
evaluated inside the graph before successors are scheduled, reusing the gate
check-before-interrupt semantics (``_run_gate_checks``) without ever
interrupting. The post-node path stops evaluating a barrier/gate-owned block
check a second time while warn/observation checks continue to run.
"""

from __future__ import annotations

import copy
import uuid
from typing import Annotated, Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from langchain_core.messages import AIMessage
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, StateGraph

from farna.core.check_engine import CheckBlockedError, CheckEngine
from farna.core.pipeline_engine.check_persist_order import CheckDefDTO
from farna.core.pipeline_engine.executor import PipelineExecutor
from farna.core.pipeline_engine.graph_cache import (
    _COMPLETED_NODES_KEY,
    _ROUTE_INACTIVE,
    _ROUTE_PENDING,
    _CompileTrace,
    _completed_sequence,
    _install_router,
    _join_activation_ready,
    _join_graph_adjacencies,
    _join_waiter_preds,
    _JoinTopology,
    _make_join_wait_fn,
    _window_route_status,
    _wrap_node_completion,
    build_graph_from_json,
    check_barrier_owned_node_ids,
)
from farna.core.pipeline_engine.node_hitl import make_check_barrier_fn

PASSING_PATTERN = "good"
FAILING_VERDICT = "bad"


def _check_def(
    node_id: str,
    *,
    name: str = "must-pass",
    failure_behaviour: str = "block",
    pattern: str = PASSING_PATTERN,
) -> CheckDefDTO:
    return CheckDefDTO(
        id=uuid.uuid4(),
        org_id=uuid.uuid4(),
        pipeline_id=uuid.uuid4(),
        node_id=node_id,
        name=name,
        check_type="regex",
        config={"field": "verdict", "pattern": pattern},
        failure_behaviour=failure_behaviour,
        version=1,
    )


def _stub_agent_factory(
    runs: list[str],
    verdicts: dict[str, str] | None = None,
    state_fields: dict[str, dict[str, Any]] | None = None,
) -> Any:
    """Return a make_node_fn replacement writing an agent contract envelope."""
    chosen = verdicts or {}
    fields = state_fields or {}

    def _factory(node_def: dict[str, Any], **_kwargs: Any) -> Any:
        node_id = str(node_def["id"])

        async def _fn(_state: dict[str, Any]) -> dict[str, Any]:
            runs.append(node_id)
            verdict = chosen.get(node_id, "ok")
            return {
                "output": {"verdict": verdict},
                "artifacts": [
                    {
                        "node_id": node_id,
                        "status": "completed",
                        "output": {"verdict": verdict},
                    }
                ],
                **fields.get(node_id, {}),
            }

        _fn.__name__ = node_id
        return _fn

    return _factory


def _compile(
    graph_json: dict[str, Any],
    *,
    check_defs: dict[str, list[CheckDefDTO]] | None = None,
    runs: list[str] | None = None,
    verdicts: dict[str, str] | None = None,
    state_fields: dict[str, dict[str, Any]] | None = None,
    pipeline_retry_policy: dict[str, Any] | None = None,
) -> Any:
    recorded = runs if runs is not None else []
    with patch(
        "farna.core.pipeline_engine.graph_cache.make_node_fn",
        new=_stub_agent_factory(recorded, verdicts, state_fields),
    ):
        compiled = build_graph_from_json(
            copy.deepcopy(graph_json),
            check_definitions_by_node=check_defs,
            pipeline_retry_policy=pipeline_retry_policy,
        )
    compiled.checkpointer = InMemorySaver()
    return compiled


def _stub_call_aware_factory(
    runs: list[str],
    verdict_on_call: dict[tuple[str, int], str],
    routes_by_call: dict[int, str] | None = None,
) -> Any:
    """Return a stub whose per-node verdict (and cond route) follows the call number."""
    routes = routes_by_call or {}
    counts: dict[str, int] = {}

    def _factory(node_def: dict[str, Any], **_kwargs: Any) -> Any:
        node_id = str(node_def["id"])

        async def _fn(_state: dict[str, Any]) -> dict[str, Any]:
            runs.append(node_id)
            counts[node_id] = counts.get(node_id, 0) + 1
            verdict = verdict_on_call.get((node_id, counts[node_id]), PASSING_PATTERN)
            update: dict[str, Any] = {
                "output": {"verdict": verdict},
                "artifacts": [
                    {
                        "node_id": node_id,
                        "status": "completed",
                        "output": {"verdict": verdict},
                    }
                ],
            }
            if node_id == "cond":
                update["route"] = routes.get(counts[node_id], "a")
            return update

        _fn.__name__ = node_id
        return _fn

    return _factory


def _compile_with_call_aware_stub(
    graph_json: dict[str, Any],
    *,
    check_defs: dict[str, list[CheckDefDTO]],
    runs: list[str],
    verdict_on_call: dict[tuple[str, int], str] | None = None,
    routes_by_call: dict[int, str] | None = None,
) -> Any:
    with patch(
        "farna.core.pipeline_engine.graph_cache.make_node_fn",
        new=_stub_call_aware_factory(runs, verdict_on_call or {}, routes_by_call),
    ):
        compiled = build_graph_from_json(
            copy.deepcopy(graph_json),
            check_definitions_by_node=check_defs,
        )
    compiled.checkpointer = InMemorySaver()
    return compiled


def _graph_edges(compiled: Any) -> set[tuple[str, str]]:
    return {(edge.source, edge.target) for edge in compiled.get_graph().edges}


def _graph_nodes(compiled: Any) -> set[str]:
    return set(compiled.get_graph().nodes)


def _initial_state(autonomy: str = "manual_approval") -> dict[str, Any]:
    return {
        "artifacts": [],
        "run_context": {"_pipeline_default_autonomy": autonomy},
    }


async def _run_compiled(
    compiled: Any,
    *,
    thread_id: str,
    autonomy: str = "manual_approval",
) -> dict[str, Any]:
    return await compiled.ainvoke(
        _initial_state(autonomy),
        {"configurable": {"thread_id": thread_id}},
    )


# ---------------------------------------------------------------------------
# Compile-time barrier insertion
# ---------------------------------------------------------------------------


def test_plain_node_with_block_check_gets_check_barrier() -> None:
    """A block check on a plain node inserts a barrier between it and successors."""
    graph = {
        "nodes": [{"id": "source", "role": None}, {"id": "next", "role": None}],
        "edges": [{"source": "source", "target": "next", "type": "normal"}],
    }
    check = _check_def("source")
    compiled = _compile(graph, check_defs={"source": [check]})

    nodes = _graph_nodes(compiled)
    edges = _graph_edges(compiled)
    assert "check_barrier_source" in nodes
    assert ("source", "check_barrier_source") in edges
    assert ("check_barrier_source", "next") in edges
    assert ("source", "next") not in edges
    assert check_barrier_owned_node_ids(graph, {"source": [check]}) == frozenset({"source"})


def test_warn_only_node_gets_no_barrier() -> None:
    """A warn-only check does not compile a barrier."""
    graph = {
        "nodes": [{"id": "source", "role": None}, {"id": "next", "role": None}],
        "edges": [{"source": "source", "target": "next", "type": "normal"}],
    }
    check = _check_def("source", failure_behaviour="warn")
    compiled = _compile(graph, check_defs={"source": [check]})

    nodes = _graph_nodes(compiled)
    assert not any(name.startswith("check_barrier_") for name in nodes)
    assert not check_barrier_owned_node_ids(graph, {"source": [check]})


def test_existing_hitl_gate_gets_node_level_barrier_fronting_gate() -> None:
    """A node with a HITL gate still gets ONE node-level barrier fronting every
    forwarding route, including the gate edge (node-level ownership)."""
    graph = {
        "nodes": [{"id": "source", "role": None}, {"id": "next", "role": None}],
        "edges": [
            {
                "source": "source",
                "target": "next",
                "type": "normal",
                "hitl_review_config": {"human_only": True},
            }
        ],
    }
    check = _check_def("source")
    compiled = _compile(graph, check_defs={"source": [check]})

    nodes = _graph_nodes(compiled)
    edges = _graph_edges(compiled)
    assert "hitl_review_source_next" in nodes
    assert "check_barrier_source" in nodes
    assert sum(name.startswith("check_barrier_") for name in nodes) == 1
    assert ("source", "check_barrier_source") in edges
    assert ("check_barrier_source", "hitl_review_source_next") in edges
    assert ("source", "hitl_review_source_next") not in edges
    assert check_barrier_owned_node_ids(graph, {"source": [check]}) == frozenset({"source"})


def test_reject_edge_is_not_treated_as_a_forwarding_successor() -> None:
    """Reject edges stay the source's reject route and are not barriered."""
    graph = {
        "nodes": [
            {"id": "source", "role": None},
            {"id": "next", "role": None},
            {"id": "reject", "role": None},
        ],
        "edges": [
            {"source": "source", "target": "next", "type": "normal"},
            {"source": "source", "target": "reject", "type": "reject"},
        ],
    }
    check = _check_def("source")
    compiled = _compile(graph, check_defs={"source": [check]})

    edges = _graph_edges(compiled)
    assert ("source", "check_barrier_source") in edges
    assert ("check_barrier_source", "next") in edges
    assert ("check_barrier_source", "reject") not in edges
    assert ("source", "reject") not in edges


# ---------------------------------------------------------------------------
# Barrier function: never interrupts, works in every autonomy level
# ---------------------------------------------------------------------------


async def _call_barrier(
    check: CheckDefDTO,
    *,
    autonomy: str,
    verdict: str,
) -> Any:
    barrier = make_check_barrier_fn(
        "source",
        check_definitions=[check],
        node_type_map={"source": "agent"},
        barrier_id="check_barrier_source",
    )
    return await barrier(
        {
            "artifacts": [
                {
                    "node_id": "source",
                    "status": "completed",
                    "output": {"verdict": verdict},
                }
            ],
            "run_context": {"_pipeline_default_autonomy": autonomy},
        }
    )


@pytest.mark.parametrize("autonomy", ["fully_autonomous", "manual_approval", "notify_on_complete"])
async def test_passing_barrier_returns_empty_without_human_or_review(autonomy: str) -> None:
    """A passing barrier never interrupts, adds no review state and never
    writes a gate/autonomy artifact."""
    check = _check_def("source")
    result = await _call_barrier(check, autonomy=autonomy, verdict=PASSING_PATTERN)
    assert not result
    assert "_hitl_reviews" not in result


@pytest.mark.parametrize("autonomy", ["fully_autonomous", "manual_approval", "notify_on_complete"])
async def test_failing_barrier_raises_check_blocked_in_every_autonomy(autonomy: str) -> None:
    """A failing block check raises CheckBlockedError even in fully_autonomous."""
    check = _check_def("source")
    with pytest.raises(CheckBlockedError, match="must-pass"):
        await _call_barrier(check, autonomy=autonomy, verdict=FAILING_VERDICT)


async def test_barrier_ignores_warn_checks() -> None:
    """The barrier runs only block checks; warn checks stay post-node."""
    block = _check_def("source", name="blocker", failure_behaviour="block", pattern=PASSING_PATTERN)
    warn = _check_def("source", name="warner", failure_behaviour="warn", pattern="never-matches")
    barrier = make_check_barrier_fn(
        "source",
        check_definitions=[block, warn],
        node_type_map={"source": "agent"},
    )
    evaluated: list[str] = []
    real = CheckEngine.evaluate_result

    def _spy(self: CheckEngine, target: Any, check_def: Any, **kwargs: Any) -> Any:
        evaluated.append(str(check_def.name))
        return real(self, target, check_def, **kwargs)

    with patch.object(CheckEngine, "evaluate_result", _spy):
        result = await barrier(
            {
                "artifacts": [
                    {
                        "node_id": "source",
                        "status": "completed",
                        "output": {"verdict": PASSING_PATTERN},
                    }
                ]
            }
        )
    assert not result
    assert evaluated == ["blocker"]


# ---------------------------------------------------------------------------
# Graph execution: fork, join, autonomy, warn-only
# ---------------------------------------------------------------------------


async def test_fork_failing_barrier_prevents_both_successors_from_running() -> None:
    """source -> branch-a/b: a failing block barrier stops both parallel successors."""
    graph = {
        "nodes": [
            {"id": "source", "role": None},
            {"id": "branch-a", "role": None},
            {"id": "branch-b", "role": None},
        ],
        "edges": [
            {"source": "source", "target": "branch-a", "type": "normal"},
            {"source": "source", "target": "branch-b", "type": "normal"},
        ],
    }
    runs: list[str] = []
    check = _check_def("source")
    compiled = _compile(graph, check_defs={"source": [check]}, runs=runs, verdicts={"source": FAILING_VERDICT})

    with pytest.raises(CheckBlockedError):
        await _run_compiled(compiled, thread_id="fork-blocked")

    assert runs == ["source"]
    assert "branch-a" not in runs
    assert "branch-b" not in runs


async def test_fork_passing_barrier_runs_both_successors() -> None:
    """The same fan-out proceeds normally when the block check passes."""
    graph = {
        "nodes": [
            {"id": "source", "role": None},
            {"id": "branch-a", "role": None},
            {"id": "branch-b", "role": None},
        ],
        "edges": [
            {"source": "source", "target": "branch-a", "type": "normal"},
            {"source": "source", "target": "branch-b", "type": "normal"},
        ],
    }
    runs: list[str] = []
    check = _check_def("source")
    compiled = _compile(graph, check_defs={"source": [check]}, runs=runs, verdicts={"source": PASSING_PATTERN})

    result = await _run_compiled(compiled, thread_id="fork-passing")

    assert set(runs) == {"source", "branch-a", "branch-b"}
    assert "_hitl_reviews" not in result
    assert not result.get("__interrupt__")


async def test_join_barrier_failure_prevents_join_and_downstream() -> None:
    """source -> branch-a/b -> join -> downstream: a barrier on one branch
    keeps join and downstream from starting."""
    graph = {
        "nodes": [
            {"id": "source", "role": None},
            {"id": "branch-a", "role": None},
            {"id": "branch-b", "role": None},
            {"id": "join", "role": None},
            {"id": "downstream", "role": None},
        ],
        "edges": [
            {"source": "source", "target": "branch-a", "type": "normal"},
            {"source": "source", "target": "branch-b", "type": "normal"},
            {"source": "branch-a", "target": "join", "type": "normal"},
            {"source": "branch-b", "target": "join", "type": "normal"},
            {"source": "join", "target": "downstream", "type": "normal"},
        ],
    }
    runs: list[str] = []
    check = _check_def("branch-a")
    compiled = _compile(
        graph,
        check_defs={"branch-a": [check]},
        runs=runs,
        verdicts={"branch-a": FAILING_VERDICT},
    )

    with pytest.raises(CheckBlockedError):
        await _run_compiled(compiled, thread_id="join-blocked")

    assert "branch-a" in runs
    assert "join" not in runs
    assert "downstream" not in runs


async def test_join_barrier_passing_runs_join_once_and_downstream() -> None:
    """A passing barrier on a branch preserves join topology: join runs once."""
    graph = {
        "nodes": [
            {"id": "source", "role": None},
            {"id": "branch-a", "role": None},
            {"id": "branch-b", "role": None},
            {"id": "join", "role": None},
            {"id": "downstream", "role": None},
        ],
        "edges": [
            {"source": "source", "target": "branch-a", "type": "normal"},
            {"source": "source", "target": "branch-b", "type": "normal"},
            {"source": "branch-a", "target": "join", "type": "normal"},
            {"source": "branch-b", "target": "join", "type": "normal"},
            {"source": "join", "target": "downstream", "type": "normal"},
        ],
    }
    runs: list[str] = []
    check = _check_def("branch-a")
    compiled = _compile(
        graph,
        check_defs={"branch-a": [check]},
        runs=runs,
        verdicts={"branch-a": PASSING_PATTERN},
    )

    await _run_compiled(compiled, thread_id="join-passing")

    assert runs.count("join") == 1
    assert runs.count("downstream") == 1


@pytest.mark.parametrize("autonomy", ["fully_autonomous", "manual_approval"])
async def test_barrier_graph_never_interrupts_in_any_autonomy(autonomy: str) -> None:
    """A passing barrier proceeds with no interrupt/human in both modes."""
    graph = {
        "nodes": [{"id": "source", "role": None}, {"id": "next", "role": None}],
        "edges": [{"source": "source", "target": "next", "type": "normal"}],
    }
    runs: list[str] = []
    check = _check_def("source")
    compiled = _compile(graph, check_defs={"source": [check]}, runs=runs, verdicts={"source": PASSING_PATTERN})

    result = await _run_compiled(compiled, thread_id=f"autonomy-{autonomy}", autonomy=autonomy)

    assert runs == ["source", "next"]
    assert not result.get("__interrupt__")
    assert "_hitl_reviews" not in result


async def test_warn_only_graph_runs_successor_without_barrier() -> None:
    """A warn-only check compiles no barrier and the graph runs normally."""
    graph = {
        "nodes": [{"id": "source", "role": None}, {"id": "next", "role": None}],
        "edges": [{"source": "source", "target": "next", "type": "normal"}],
    }
    runs: list[str] = []
    check = _check_def("source", failure_behaviour="warn", pattern="never")
    compiled = _compile(graph, check_defs={"source": [check]}, runs=runs, verdicts={"source": FAILING_VERDICT})

    await _run_compiled(compiled, thread_id="warn-only")

    assert runs == ["source", "next"]
    assert not any(name.startswith("check_barrier_") for name in _graph_nodes(compiled))


# ---------------------------------------------------------------------------
# Router / conditional / loop / LLM routing: barrier sits before the route
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "graph"),
    [
        (
            "router",
            {
                "nodes": [
                    {"id": "first", "role": None},
                    {
                        "id": "source",
                        "node_type": "router",
                        "router_config": {"rules": [{"default": True, "target": "next"}]},
                    },
                    {"id": "next", "role": None},
                ],
                "edges": [
                    {"source": "first", "target": "source", "type": "normal"},
                    {"source": "source", "target": "next", "type": "normal"},
                ],
            },
        ),
        (
            "conditional",
            {
                "nodes": [{"id": "source", "role": None}, {"id": "next", "role": None}],
                "edges": [
                    {
                        "source": "source",
                        "target": "next",
                        "type": "conditional",
                        "condition_expression": "verdict == 'ok'",
                        "default_target": "next",
                    }
                ],
            },
        ),
        (
            "loop",
            {
                "nodes": [{"id": "source", "role": None}, {"id": "next", "role": None}],
                "edges": [
                    {"source": "source", "target": "next", "type": "normal"},
                    {
                        "source": "source",
                        "target": "next",
                        "type": "loop",
                        "max_iterations": 2,
                        "condition_expression": "false",
                        "default_target": "next",
                    },
                ],
            },
        ),
        (
            "llm",
            {
                "nodes": [
                    {"id": "source", "role": None, "routing_mode": "llm", "default_target": "next"},
                    {"id": "next", "role": None},
                ],
                "edges": [{"source": "source", "target": "next", "type": "normal"}],
            },
        ),
    ],
)
def test_routing_branches_route_from_the_barrier_not_around_it(name: str, graph: dict[str, Any]) -> None:
    """Every forwarding branch attaches its router/counter to the barrier, so
    a block barrier still sits before downstream can be selected."""
    check = _check_def("source")
    compiled = _compile(graph, check_defs={"source": [check]})

    nodes = _graph_nodes(compiled)
    edges = _graph_edges(compiled)
    assert "check_barrier_source" in nodes, name
    assert ("source", "check_barrier_source") in edges, name
    assert ("source", "next") not in edges, name


# ---------------------------------------------------------------------------
# Resume / retry / re-run
# ---------------------------------------------------------------------------


async def test_resume_after_interrupt_keeps_single_barrier_evaluation() -> None:
    """A passing barrier completes once, then a later gate interrupt/resume
    continues without re-evaluating the barrier or duplicating its edge."""
    graph = {
        "nodes": [
            {"id": "source", "role": None},
            {"id": "review", "node_type": "hitl", "hitl_config": {"human_only": True}},
            {"id": "finish", "role": None},
        ],
        "edges": [
            {"source": "source", "target": "review", "type": "normal"},
            {"source": "review", "target": "finish", "type": "normal"},
        ],
    }
    runs: list[str] = []
    check = _check_def("source")
    compiled = _compile(graph, check_defs={"source": [check]}, runs=runs, verdicts={"source": PASSING_PATTERN})
    config = {"configurable": {"thread_id": "resume-barrier"}}

    evaluations: list[str] = []
    real = CheckEngine.evaluate_result

    def _spy(self: CheckEngine, target: Any, check_def: Any, **kwargs: Any) -> Any:
        evaluations.append(str(check_def.name))
        return real(self, target, check_def, **kwargs)

    with patch.object(CheckEngine, "evaluate_result", _spy):
        first = await compiled.ainvoke(_initial_state("manual_approval"), config)
        assert first.get("__interrupt__")
        assert runs == ["source"]
        assert evaluations == ["must-pass"]
        await compiled.aupdate_state(
            config,
            {"_hitl_decision": {"review_id": "hitl_review_review_finish", "action": "approved"}},
        )
        final = await compiled.ainvoke(None, config)

    assert "finish" in runs
    assert evaluations == ["must-pass"]
    assert final is not None


async def test_blocked_run_remains_blocked_on_resume_and_never_runs_successor() -> None:
    """A blocked barrier checkpoints no completed successor; resuming stays blocked."""
    graph = {
        "nodes": [{"id": "source", "role": None}, {"id": "next", "role": None}],
        "edges": [{"source": "source", "target": "next", "type": "normal"}],
    }
    runs: list[str] = []
    check = _check_def("source")
    compiled = _compile(graph, check_defs={"source": [check]}, runs=runs, verdicts={"source": FAILING_VERDICT})
    config = {"configurable": {"thread_id": "blocked-resume"}}

    with pytest.raises(CheckBlockedError):
        await compiled.ainvoke(_initial_state(), config)
    with pytest.raises(CheckBlockedError):
        await compiled.ainvoke(None, config)

    assert "next" not in runs


async def test_retry_policy_compile_keeps_single_barrier_edge_and_execution() -> None:
    """A retry-policy graph still compiles one barrier edge and runs the check once."""
    graph = {
        "nodes": [{"id": "source", "role": None}, {"id": "next", "role": None}],
        "edges": [{"source": "source", "target": "next", "type": "normal"}],
    }
    runs: list[str] = []
    check = _check_def("source")
    compiled = _compile(
        graph,
        check_defs={"source": [check]},
        runs=runs,
        verdicts={"source": PASSING_PATTERN},
        pipeline_retry_policy={"on": ["failure"], "max_retries": 2},
    )
    edges = _graph_edges(compiled)
    assert edges == {
        ("__start__", "source"),
        ("source", "check_barrier_source"),
        ("check_barrier_source", "next"),
        ("next", "__end__"),
    }

    evaluations: list[str] = []
    real = CheckEngine.evaluate_result

    def _spy(self: CheckEngine, target: Any, check_def: Any, **kwargs: Any) -> Any:
        evaluations.append(str(check_def.name))
        return real(self, target, check_def, **kwargs)

    with patch.object(CheckEngine, "evaluate_result", _spy):
        await _run_compiled(compiled, thread_id="retry-policy")

    assert runs == ["source", "next"]
    assert evaluations == ["must-pass"]


# ---------------------------------------------------------------------------
# Post-node path: block checks owned by a barrier/gate are not re-evaluated
# ---------------------------------------------------------------------------


async def _stream_graph_status(
    graph: dict[str, Any],
    check_defs: dict[str, list[CheckDefDTO]],
    *,
    runs: list[str],
    verdicts: dict[str, str],
    state_fields: dict[str, dict[str, Any]] | None = None,
    autonomy: str = "manual_approval",
    pipeline_retry_policy: dict[str, Any] | None = None,
) -> tuple[str, str | None]:
    compiled = _compile(
        graph,
        check_defs=check_defs,
        runs=runs,
        verdicts=verdicts,
        state_fields=state_fields,
        pipeline_retry_policy=pipeline_retry_policy,
    )
    executor = PipelineExecutor(MagicMock())
    broker = MagicMock()
    node_ids = {str(node["id"]) for node in graph["nodes"]}
    owned = check_barrier_owned_node_ids(graph, check_defs)
    status, code, _detail, _usage = await executor._stream_graph(
        compiled,
        _initial_state(autonomy),
        {"configurable": {"thread_id": str(uuid.uuid4())}},
        node_ids,
        broker,
        uuid.uuid4(),
        completed_node_outputs={},
        check_definitions_by_node=check_defs,
        node_type_map=dict.fromkeys(node_ids, "agent"),
        block_check_owned_nodes=owned,
    )
    return status, code


async def test_executor_reports_check_failed_for_failing_barrier_and_runs_no_successor() -> None:
    """End-to-end stream seam: a failing barrier maps to check_failed/check.blocked."""
    graph = {
        "nodes": [{"id": "source", "role": None}, {"id": "next", "role": None}],
        "edges": [{"source": "source", "target": "next", "type": "normal"}],
    }
    runs: list[str] = []
    check = _check_def("source")

    status, code = await _stream_graph_status(
        graph,
        {"source": [check]},
        runs=runs,
        verdicts={"source": FAILING_VERDICT},
    )

    assert status == "check_failed"
    assert code == "check.blocked"
    assert "next" not in runs


async def test_block_check_evaluated_once_and_warn_check_still_post_node() -> None:
    """The barrier evaluates the block check once; the post-node path skips it
    but still evaluates the warn check once."""
    graph = {
        "nodes": [{"id": "source", "role": None}, {"id": "next", "role": None}],
        "edges": [{"source": "source", "target": "next", "type": "normal"}],
    }
    runs: list[str] = []
    block = _check_def("source", name="blocker", failure_behaviour="block", pattern=PASSING_PATTERN)
    warn = _check_def("source", name="warner", failure_behaviour="warn", pattern="never-matches")
    evaluations: list[str] = []
    real = CheckEngine.evaluate_result

    def _spy(self: CheckEngine, target: Any, check_def: Any, **kwargs: Any) -> Any:
        evaluations.append(str(check_def.name))
        return real(self, target, check_def, **kwargs)

    with patch.object(CheckEngine, "evaluate_result", _spy):
        status, code = await _stream_graph_status(
            graph,
            {"source": [block, warn]},
            runs=runs,
            verdicts={"source": PASSING_PATTERN},
        )

    assert status == "complete"
    assert code is None
    assert evaluations.count("blocker") == 1
    assert evaluations.count("warner") == 1
    assert runs == ["source", "next"]


async def test_post_node_seam_skips_barrier_owned_block_but_runs_warn() -> None:
    """Direct stream seam test: a barrier-owned block check is not evaluated
    post-node while a warn check still runs."""
    block = _check_def("source", name="blocker", failure_behaviour="block", pattern="never-matches")
    warn = _check_def("source", name="warner", failure_behaviour="warn", pattern="never-matches")
    evaluations: list[str] = []
    real = CheckEngine.evaluate_result

    def _spy(self: CheckEngine, target: Any, check_def: Any, **kwargs: Any) -> Any:
        evaluations.append(str(check_def.name))
        return real(self, target, check_def, **kwargs)

    # No barrier is compiled in this synthetic stream: block_check_owned_nodes
    # models the compiler's ownership decision for the post-node seam only.
    executor = PipelineExecutor(MagicMock())
    broker = MagicMock()
    event = {
        "event": "on_chain_end",
        "name": "source",
        "data": {"output": _stub_output("source", PASSING_PATTERN)},
    }

    async def _astream(_state: Any, _config: Any, *, version: str = "v2") -> Any:
        yield event

    compiled = MagicMock()
    compiled.astream_events = _astream

    with patch.object(CheckEngine, "evaluate_result", _spy):
        status, code, _detail, _usage = await executor._stream_graph(
            compiled,
            None,
            {"configurable": {"thread_id": "seam"}},
            {"source"},
            broker,
            uuid.uuid4(),
            completed_node_outputs={},
            check_definitions_by_node={"source": [block, warn]},
            node_type_map={"source": "agent"},
            block_check_owned_nodes=frozenset({"source"}),
        )

    assert status == "complete"
    assert code is None
    assert evaluations == ["warner"]


def _stub_output(node_id: str, verdict: str) -> dict[str, Any]:
    return {
        "output": {
            "artifacts": [
                {
                    "node_id": node_id,
                    "status": "completed",
                    "output": {"verdict": verdict},
                }
            ],
            "output": {"verdict": verdict},
        }
    }


async def test_existing_hitl_gate_does_not_get_post_node_block_second_evaluation() -> None:
    """A HITL-gated node's block check is evaluated in the gate exactly once;
    the post-node path does not evaluate it again."""
    graph = {
        "nodes": [{"id": "source", "role": None}, {"id": "next", "role": None}],
        "edges": [
            {
                "source": "source",
                "target": "next",
                "type": "normal",
                "hitl_review_config": {"human_only": False},
            }
        ],
    }
    check = _check_def("source", name="blocker", failure_behaviour="block", pattern=PASSING_PATTERN)
    evaluations: list[str] = []
    real = CheckEngine.evaluate_result

    def _spy(self: CheckEngine, target: Any, check_def: Any, **kwargs: Any) -> Any:
        evaluations.append(str(check_def.name))
        return real(self, target, check_def, **kwargs)

    compiled = _compile(
        graph,
        check_defs={"source": [check]},
        runs=[],
        verdicts={"source": PASSING_PATTERN},
    )
    assert "check_barrier_source" in _graph_nodes(compiled)
    assert ("check_barrier_source", "hitl_review_source_next") in _graph_edges(compiled)
    executor = PipelineExecutor(MagicMock())
    broker = MagicMock()

    with (
        patch("farna.core.pipeline_engine.node_hitl.is_autonomy_gating_enabled", AsyncMock(return_value=False)),
        patch.object(CheckEngine, "evaluate_result", _spy),
    ):
        status, code, _detail, _usage = await executor._stream_graph(
            compiled,
            _initial_state("fully_autonomous"),
            {"configurable": {"thread_id": "gate-once"}},
            {"source", "next"},
            broker,
            uuid.uuid4(),
            completed_node_outputs={},
            check_definitions_by_node={"source": [check]},
            node_type_map={"source": "agent", "next": "agent"},
            block_check_owned_nodes=check_barrier_owned_node_ids(graph, {"source": [check]}),
        )

    assert status == "complete"
    assert code is None
    assert evaluations.count("blocker") == 1


# ---------------------------------------------------------------------------
# Barrier never emits model-judge / autonomy artefacts; no human interrupt
# ---------------------------------------------------------------------------


async def test_barrier_passing_does_not_append_to_hitl_reviews() -> None:
    """The barrier returns no _hitl_reviews entry even in manual approval."""
    check = _check_def("source")
    barrier = make_check_barrier_fn(
        "source",
        check_definitions=[check],
        node_type_map={"source": "agent"},
    )
    state = {
        "artifacts": [{"node_id": "source", "status": "completed", "output": {"verdict": PASSING_PATTERN}}],
        "_hitl_reviews": [],
        "run_context": {"_pipeline_default_autonomy": "manual_approval"},
    }
    result = await barrier(state)
    assert not result
    assert not state["_hitl_reviews"]


def test_barrier_does_not_use_interrupt_or_autonomy_helpers() -> None:
    """A structural guard: the barrier closure never calls interrupt and never
    consults autonomy skip/approve helpers (so it cannot skip a block check)."""
    source = make_check_barrier_fn("source", check_definitions=[_check_def("source")]).__code__.co_names
    assert "interrupt" not in source
    assert "should_skip_hitl_review" not in source
    assert "should_notify_on_complete" not in source
    assert "resolve_autonomy" not in source


async def test_barrier_model_judge_uses_gate_check_semantics() -> None:
    """A model_judge block check resolves a judge via the same gate-check
    pipeline (not a duplicate implementation)."""
    check = CheckDefDTO(
        id=uuid.uuid4(),
        org_id=uuid.uuid4(),
        node_id="source",
        name="judge-block",
        check_type="model_judge",
        config={"field": "verdict", "model_backend_id": str(uuid.uuid4())},
        failure_behaviour="block",
    )
    judging = {"score": 0.2, "passed": False, "detail": "bad"}
    import json

    class _Backend:
        async def invoke(self, messages: list[Any], **kwargs: Any) -> AIMessage:
            return AIMessage(content=json.dumps(judging))

    class _Hub:
        async def get(self, backend_id: Any, **kwargs: Any) -> _Backend:
            return _Backend()

    barrier = make_check_barrier_fn(
        "source",
        check_definitions=[check],
        node_type_map={"source": "agent"},
    )
    with patch("farna.core.pipeline_engine.decorator.get_model_backend_hub", return_value=_Hub()), pytest.raises(CheckBlockedError, match="judge-block"):
        await barrier({"artifacts": [{"node_id": "source", "status": "completed", "output": {"verdict": "anything"}}]})


def test_terminal_node_with_block_check_gets_terminal_barrier() -> None:
    """A checked node with no successors still gets a terminal barrier so the
    block check remains enforced."""
    graph = {"nodes": [{"id": "only", "role": None}], "edges": []}
    check = _check_def("only")
    compiled = _compile(graph, check_defs={"only": [check]})

    edges = _graph_edges(compiled)
    assert ("only", "check_barrier_only") in edges
    assert check_barrier_owned_node_ids(graph, {"only": [check]}) == frozenset({"only"})


def test_guardrail_typed_block_check_gets_no_check_barrier() -> None:
    """Guardrail-typed defs are interception-owned and do not compile a check barrier."""
    graph = {
        "nodes": [{"id": "source", "role": None}, {"id": "next", "role": None}],
        "edges": [{"source": "source", "target": "next", "type": "normal"}],
    }
    guardrail = _check_def("source", name="guardrail", failure_behaviour="block")
    guardrail.check_type = "guardrail"
    compiled = _compile(graph, check_defs={"source": [guardrail]})

    assert not any(name.startswith("check_barrier_") for name in _graph_nodes(compiled))
    assert not check_barrier_owned_node_ids(graph, {"source": [guardrail]})


def test_check_barrier_owned_node_ids_handles_missing_inputs() -> None:
    """The ownership helper is total over absent/non-dict graph inputs."""
    check = _check_def("source")
    assert not check_barrier_owned_node_ids({}, {"source": [check]})
    assert not check_barrier_owned_node_ids({"nodes": [], "edges": []}, None)
    assert not check_barrier_owned_node_ids(None, {"source": [check]})  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# Node-level barrier ownership: every forwarding route is behind the barrier
# ---------------------------------------------------------------------------


async def test_mixed_gated_and_ungated_fan_out_failing_barrier_blocks_ungated_successor() -> None:
    """Critical 1: with one gated edge and one plain edge from a checked node,
    the node-level barrier blocks BOTH successors before the gate can run."""
    graph = {
        "nodes": [
            {"id": "source", "role": None},
            {"id": "gated", "role": None},
            {"id": "ungated", "role": None},
        ],
        "edges": [
            {
                "source": "source",
                "target": "gated",
                "type": "normal",
                "hitl_review_config": {"human_only": False},
            },
            {"source": "source", "target": "ungated", "type": "normal"},
        ],
    }
    runs: list[str] = []
    check = _check_def("source")
    compiled = _compile(graph, check_defs={"source": [check]}, runs=runs, verdicts={"source": FAILING_VERDICT})

    edges = _graph_edges(compiled)
    assert ("source", "check_barrier_source") in edges
    assert ("source", "ungated") not in edges
    assert ("source", "hitl_review_source_gated") not in edges
    assert ("check_barrier_source", "ungated") in edges
    assert ("check_barrier_source", "hitl_review_source_gated") in edges

    status, code = await _stream_graph_status(graph, {"source": [check]}, runs=runs, verdicts={"source": FAILING_VERDICT})
    assert status == "check_failed"
    assert code == "check.blocked"
    assert runs == ["source"]
    assert "ungated" not in runs
    assert "gated" not in runs


async def test_condition_skippable_gate_still_blocked_by_barrier_before_gate_condition() -> None:
    """Critical 2: a gate with a falsy condition cannot skip the block check —
    the barrier runs first and blocks the run."""
    graph = {
        "nodes": [{"id": "source", "role": None}, {"id": "next", "role": None}],
        "edges": [
            {
                "source": "source",
                "target": "next",
                "type": "normal",
                "hitl_review_config": {
                    "human_only": False,
                    "condition": "verdict == 'never'",
                },
            }
        ],
    }
    runs: list[str] = []
    check = _check_def("source")
    status, code = await _stream_graph_status(
        graph,
        {"source": [check]},
        runs=runs,
        verdicts={"source": FAILING_VERDICT},
    )
    assert status == "check_failed"
    assert code == "check.blocked"
    assert runs == ["source"]
    assert "next" not in runs


async def test_two_gated_edges_from_one_source_evaluate_block_check_once_and_block_both() -> None:
    """Major 1: multiple gates on one source share the single barrier block-check
    evaluation; a failure blocks both successors."""
    graph = {
        "nodes": [
            {"id": "source", "role": None},
            {"id": "a", "role": None},
            {"id": "b", "role": None},
        ],
        "edges": [
            {
                "source": "source",
                "target": "a",
                "type": "normal",
                "hitl_review_config": {"human_only": False, "condition": "verdict == 'never'"},
            },
            {
                "source": "source",
                "target": "b",
                "type": "normal",
                "hitl_review_config": {"human_only": False, "condition": "verdict == 'never'"},
            },
        ],
    }
    runs: list[str] = []
    check = _check_def("source")
    evaluations: list[str] = []
    real = CheckEngine.evaluate_result

    def _spy(self: CheckEngine, target: Any, check_def: Any, **kwargs: Any) -> Any:
        evaluations.append(str(check_def.name))
        return real(self, target, check_def, **kwargs)

    with patch.object(CheckEngine, "evaluate_result", _spy):
        status, code = await _stream_graph_status(
            graph,
            {"source": [check]},
            runs=runs,
            verdicts={"source": FAILING_VERDICT},
        )
    assert status == "check_failed"
    assert code == "check.blocked"
    assert evaluations == ["must-pass"]
    assert runs == ["source"]
    assert "a" not in runs
    assert "b" not in runs


# ---------------------------------------------------------------------------
# Join / convergence: conditional, gated and multi-hop barrier paths
# ---------------------------------------------------------------------------


async def test_conditional_into_join_failing_barrier_never_starts_join() -> None:
    """Critical 3: a conditional edge into a converging join cannot outrun a
    failing barrier on another incoming path."""
    graph = {
        "nodes": [
            {"id": "source", "role": None},
            {"id": "branch-a", "role": None},
            {"id": "branch-b", "role": None},
            {"id": "join", "role": None},
            {"id": "downstream", "role": None},
        ],
        "edges": [
            {"source": "source", "target": "branch-a", "type": "normal"},
            {"source": "source", "target": "branch-b", "type": "normal"},
            {"source": "branch-a", "target": "join", "type": "normal"},
            {
                "source": "branch-b",
                "target": "join",
                "type": "conditional",
                "condition_expression": "verdict == 'never'",
                "default_target": "join",
            },
            {"source": "join", "target": "downstream", "type": "normal"},
        ],
    }
    runs: list[str] = []
    check = _check_def("branch-a")
    status, code = await _stream_graph_status(
        graph,
        {"branch-a": [check]},
        runs=runs,
        verdicts={"branch-a": FAILING_VERDICT},
    )
    assert status == "check_failed"
    assert code == "check.blocked"
    assert "branch-a" in runs
    assert "join" not in runs
    assert "downstream" not in runs


async def test_conditional_into_join_passing_barrier_runs_join_once() -> None:
    graph = {
        "nodes": [
            {"id": "source", "role": None},
            {"id": "branch-a", "role": None},
            {"id": "branch-b", "role": None},
            {"id": "join", "role": None},
            {"id": "downstream", "role": None},
        ],
        "edges": [
            {"source": "source", "target": "branch-a", "type": "normal"},
            {"source": "source", "target": "branch-b", "type": "normal"},
            {"source": "branch-a", "target": "join", "type": "normal"},
            {
                "source": "branch-b",
                "target": "join",
                "type": "conditional",
                "condition_expression": "verdict == 'never'",
                "default_target": "join",
            },
            {"source": "join", "target": "downstream", "type": "normal"},
        ],
    }
    runs: list[str] = []
    check = _check_def("branch-a")
    compiled = _compile(graph, check_defs={"branch-a": [check]}, runs=runs, verdicts={"branch-a": PASSING_PATTERN})
    await _run_compiled(compiled, thread_id="conditional-join-passing")
    assert runs.count("join") == 1
    assert runs.count("downstream") == 1


async def test_multihop_barrier_into_join_failing_barrier_never_starts_join() -> None:
    """Critical 3: barrier -> mid -> join beside branch-b -> join."""
    graph = {
        "nodes": [
            {"id": "source", "role": None},
            {"id": "branch-a", "role": None},
            {"id": "branch-b", "role": None},
            {"id": "mid", "role": None},
            {"id": "join", "role": None},
            {"id": "downstream", "role": None},
        ],
        "edges": [
            {"source": "source", "target": "branch-a", "type": "normal"},
            {"source": "source", "target": "branch-b", "type": "normal"},
            {"source": "branch-a", "target": "mid", "type": "normal"},
            {"source": "mid", "target": "join", "type": "normal"},
            {"source": "branch-b", "target": "join", "type": "normal"},
            {"source": "join", "target": "downstream", "type": "normal"},
        ],
    }
    runs: list[str] = []
    check = _check_def("branch-a")
    status, code = await _stream_graph_status(
        graph,
        {"branch-a": [check]},
        runs=runs,
        verdicts={"branch-a": FAILING_VERDICT},
    )
    assert status == "check_failed"
    assert code == "check.blocked"
    assert "join" not in runs
    assert "downstream" not in runs


async def test_multihop_barrier_into_join_passing_barrier_runs_join_once() -> None:
    graph = {
        "nodes": [
            {"id": "source", "role": None},
            {"id": "branch-a", "role": None},
            {"id": "branch-b", "role": None},
            {"id": "mid", "role": None},
            {"id": "join", "role": None},
            {"id": "downstream", "role": None},
        ],
        "edges": [
            {"source": "source", "target": "branch-a", "type": "normal"},
            {"source": "source", "target": "branch-b", "type": "normal"},
            {"source": "branch-a", "target": "mid", "type": "normal"},
            {"source": "mid", "target": "join", "type": "normal"},
            {"source": "branch-b", "target": "join", "type": "normal"},
            {"source": "join", "target": "downstream", "type": "normal"},
        ],
    }
    runs: list[str] = []
    check = _check_def("branch-a")
    compiled = _compile(graph, check_defs={"branch-a": [check]}, runs=runs, verdicts={"branch-a": PASSING_PATTERN})
    await _run_compiled(compiled, thread_id="multi-hop-join-passing")
    assert runs.count("join") == 1
    assert runs.count("downstream") == 1


async def test_gated_incoming_path_into_join_failing_barrier_never_starts_join() -> None:
    """A HITL-gated incoming path beside a plain path: barrier blocks before
    the gate and before the converging join."""
    graph = {
        "nodes": [
            {"id": "source", "role": None},
            {"id": "gated-path", "role": None},
            {"id": "plain-path", "role": None},
            {"id": "join", "role": None},
            {"id": "downstream", "role": None},
        ],
        "edges": [
            {"source": "source", "target": "gated-path", "type": "normal"},
            {"source": "source", "target": "plain-path", "type": "normal"},
            {
                "source": "gated-path",
                "target": "join",
                "type": "normal",
                "hitl_review_config": {"human_only": False, "condition": "verdict == 'never'"},
            },
            {"source": "plain-path", "target": "join", "type": "normal"},
            {"source": "join", "target": "downstream", "type": "normal"},
        ],
    }
    runs: list[str] = []
    check = _check_def("gated-path")
    status, code = await _stream_graph_status(
        graph,
        {"gated-path": [check]},
        runs=runs,
        verdicts={"gated-path": FAILING_VERDICT},
    )
    assert status == "check_failed"
    assert code == "check.blocked"
    assert "join" not in runs
    assert "downstream" not in runs


async def test_gated_incoming_path_into_join_passing_barrier_runs_join_once() -> None:
    graph = {
        "nodes": [
            {"id": "source", "role": None},
            {"id": "gated-path", "role": None},
            {"id": "plain-path", "role": None},
            {"id": "join", "role": None},
            {"id": "downstream", "role": None},
        ],
        "edges": [
            {"source": "source", "target": "gated-path", "type": "normal"},
            {"source": "source", "target": "plain-path", "type": "normal"},
            {
                "source": "gated-path",
                "target": "join",
                "type": "normal",
                "hitl_review_config": {"human_only": False, "condition": "verdict == 'never'"},
            },
            {"source": "plain-path", "target": "join", "type": "normal"},
            {"source": "join", "target": "downstream", "type": "normal"},
        ],
    }
    runs: list[str] = []
    check = _check_def("gated-path")
    compiled = _compile(graph, check_defs={"gated-path": [check]}, runs=runs, verdicts={"gated-path": PASSING_PATTERN})
    await _run_compiled(compiled, thread_id="gated-join-passing")
    assert runs.count("join") == 1
    assert runs.count("downstream") == 1


async def test_conditional_branch_skipping_does_not_deadlock_join() -> None:
    """Conditional chooses route 'a' (not 'b'); both alternatives converge on
    the join. The barrier waits for a, skips b as inactive, and runs the join
    once without deadlocking."""
    graph = {
        "nodes": [
            {"id": "cond", "role": None},
            {"id": "a", "role": None},
            {"id": "b", "role": None},
            {"id": "join", "role": None},
            {"id": "downstream", "role": None},
        ],
        "edges": [
            {
                "source": "cond",
                "target": "a",
                "type": "conditional",
                "condition_expression": "route == 'a'",
                "default_target": "a",
            },
            {
                "source": "cond",
                "target": "b",
                "type": "conditional",
                "condition_expression": "route == 'b'",
                "default_target": "a",
            },
            {"source": "a", "target": "join", "type": "normal"},
            {"source": "b", "target": "join", "type": "normal"},
            {"source": "join", "target": "downstream", "type": "normal"},
        ],
    }
    runs: list[str] = []
    check = _check_def("cond")
    compiled = _compile(
        graph,
        check_defs={"cond": [check]},
        runs=runs,
        verdicts={"cond": PASSING_PATTERN, "a": "ok", "b": "ok"},
        state_fields={"cond": {"route": "a"}},
    )
    await _run_compiled(compiled, thread_id="conditional-skip-join")
    assert "a" in runs
    assert "b" not in runs
    assert runs.count("join") == 1
    assert runs.count("downstream") == 1


async def test_conditional_branch_skip_with_failing_barrier_blocks_join() -> None:
    graph = {
        "nodes": [
            {"id": "cond", "role": None},
            {"id": "a", "role": None},
            {"id": "b", "role": None},
            {"id": "join", "role": None},
            {"id": "downstream", "role": None},
        ],
        "edges": [
            {
                "source": "cond",
                "target": "a",
                "type": "conditional",
                "condition_expression": "route == 'a'",
                "default_target": "a",
            },
            {
                "source": "cond",
                "target": "b",
                "type": "conditional",
                "condition_expression": "route == 'b'",
                "default_target": "a",
            },
            {"source": "a", "target": "join", "type": "normal"},
            {"source": "b", "target": "join", "type": "normal"},
            {"source": "join", "target": "downstream", "type": "normal"},
        ],
    }
    runs: list[str] = []
    check = _check_def("cond")
    status, code = await _stream_graph_status(
        graph,
        {"cond": [check]},
        runs=runs,
        verdicts={"cond": FAILING_VERDICT, "a": "ok", "b": "ok"},
        state_fields={"cond": {"route": "a"}},
    )
    assert status == "check_failed"
    assert code == "check.blocked"
    assert runs == ["cond"]
    assert "join" not in runs
    assert "downstream" not in runs


# ---------------------------------------------------------------------------
# Loop graphs with barriers: no join-waiter deadlock and loop re-dispatch
# ---------------------------------------------------------------------------


def _loop_self_graph() -> dict[str, Any]:
    return {
        "nodes": [{"id": "entry", "role": None}, {"id": "worker", "role": None}, {"id": "done", "role": None}],
        "edges": [
            {"source": "entry", "target": "worker", "type": "normal"},
            {
                "source": "worker",
                "target": "worker",
                "type": "loop",
                "max_iterations": 3,
                "default_target": "done",
            },
        ],
    }


async def test_loop_self_passing_barrier_on_worker_runs_full_iterations_and_done() -> None:
    """A passing block check on a self-loop target neither deadlocks nor skips the loop."""
    runs: list[str] = []
    check = _check_def("worker")
    compiled = _compile(
        _loop_self_graph(),
        check_defs={"worker": [check]},
        runs=runs,
        verdicts={"worker": PASSING_PATTERN},
    )
    result = await _run_compiled(compiled, thread_id="loop-self-worker-pass")
    assert runs == ["entry", "worker", "worker", "worker", "done"]
    assert not result.get("__interrupt__")


async def test_loop_self_passing_barrier_on_entry_runs_full_iterations_and_done() -> None:
    """An upstream barrier before the loop still lets every iteration and exit run."""
    runs: list[str] = []
    check = _check_def("entry")
    compiled = _compile(
        _loop_self_graph(),
        check_defs={"entry": [check]},
        runs=runs,
        verdicts={"entry": PASSING_PATTERN},
    )
    result = await _run_compiled(compiled, thread_id="loop-self-entry-pass")
    assert runs == ["entry", "worker", "worker", "worker", "done"]
    assert not result.get("__interrupt__")


async def test_loop_self_passing_entry_barrier_stream_completes_all_iterations() -> None:
    """The executor stream seam reports complete with the full loop run, not a skipped run."""
    runs: list[str] = []
    check = _check_def("entry")
    status, code = await _stream_graph_status(
        _loop_self_graph(),
        {"entry": [check]},
        runs=runs,
        verdicts={"entry": PASSING_PATTERN},
    )
    assert status == "complete"
    assert code is None
    assert runs == ["entry", "worker", "worker", "worker", "done"]


async def test_loop_self_failing_barrier_on_worker_blocks_before_done() -> None:
    runs: list[str] = []
    check = _check_def("worker")
    compiled = _compile(
        _loop_self_graph(),
        check_defs={"worker": [check]},
        runs=runs,
        verdicts={"worker": FAILING_VERDICT},
    )
    with pytest.raises(CheckBlockedError):
        await _run_compiled(compiled, thread_id="loop-self-worker-fail")
    assert runs == ["entry", "worker"]
    assert "done" not in runs


async def test_loop_self_failing_barrier_on_entry_blocks_before_worker() -> None:
    runs: list[str] = []
    check = _check_def("entry")
    compiled = _compile(
        _loop_self_graph(),
        check_defs={"entry": [check]},
        runs=runs,
        verdicts={"entry": FAILING_VERDICT},
    )
    with pytest.raises(CheckBlockedError):
        await _run_compiled(compiled, thread_id="loop-self-entry-fail")
    assert runs == ["entry"]


def _loop_back_to_join_graph() -> dict[str, Any]:
    return {
        "nodes": [
            {"id": "source", "role": None},
            {"id": "a", "role": None},
            {"id": "b", "role": None},
            {"id": "join", "role": None},
            {"id": "downstream", "role": None},
        ],
        "edges": [
            {"source": "source", "target": "a", "type": "normal"},
            {"source": "source", "target": "b", "type": "normal"},
            {"source": "a", "target": "join", "type": "normal"},
            {"source": "b", "target": "join", "type": "normal"},
            {
                "source": "join",
                "target": "join",
                "type": "loop",
                "max_iterations": 3,
                "default_target": "downstream",
            },
        ],
    }


async def test_loop_back_to_join_passing_barrier_runs_join_and_downstream() -> None:
    """A barrier-affected join that loops back to itself runs each iteration once."""
    runs: list[str] = []
    check = _check_def("a")
    compiled = _compile(
        _loop_back_to_join_graph(),
        check_defs={"a": [check]},
        runs=runs,
        verdicts={"a": PASSING_PATTERN},
    )
    await _run_compiled(compiled, thread_id="loop-back-to-join-pass")
    assert "a" in runs
    assert "b" in runs
    assert runs.count("join") == 3
    assert runs.count("downstream") == 1


async def test_loop_back_to_join_failing_barrier_blocks_join_and_downstream() -> None:
    """A failing barrier on one incoming path blocks the looping join entirely."""
    runs: list[str] = []
    check = _check_def("a")
    compiled = _compile(
        _loop_back_to_join_graph(),
        check_defs={"a": [check]},
        runs=runs,
        verdicts={"a": FAILING_VERDICT},
    )
    with pytest.raises(CheckBlockedError):
        await _run_compiled(compiled, thread_id="loop-back-to-join-fail")
    assert "a" in runs
    assert "join" not in runs
    assert "downstream" not in runs


def _loop_back_to_checked_node_graph() -> dict[str, Any]:
    return {
        "nodes": [
            {"id": "source", "role": None},
            {"id": "a", "role": None},
            {"id": "b", "role": None},
            {"id": "join", "role": None},
            {"id": "downstream", "role": None},
        ],
        "edges": [
            {"source": "source", "target": "a", "type": "normal"},
            {"source": "source", "target": "b", "type": "normal"},
            {"source": "a", "target": "join", "type": "normal"},
            {"source": "b", "target": "join", "type": "normal"},
            {
                "source": "join",
                "target": "a",
                "type": "loop",
                "max_iterations": 3,
                "default_target": "downstream",
            },
        ],
    }


async def test_loop_back_to_checked_node_passing_barrier_iterates_and_reaches_default() -> None:
    """A checked loop target re-runs each iteration and exits to the default target."""
    runs: list[str] = []
    check = _check_def("a")
    compiled = _compile(
        _loop_back_to_checked_node_graph(),
        check_defs={"a": [check]},
        runs=runs,
        verdicts={"a": PASSING_PATTERN},
    )
    await _run_compiled(compiled, thread_id="loop-back-to-a-pass")
    assert runs.count("a") == 3
    assert runs.count("join") == 3
    assert runs.count("downstream") == 1


async def test_loop_back_to_checked_node_failing_barrier_stops_the_loop() -> None:
    """A failing barrier on a loop target stops the joined loop before downstream."""
    runs: list[str] = []
    check = _check_def("a")
    compiled = _compile(
        _loop_back_to_checked_node_graph(),
        check_defs={"a": [check]},
        runs=runs,
        verdicts={"a": FAILING_VERDICT},
    )
    with pytest.raises(CheckBlockedError):
        await _run_compiled(compiled, thread_id="loop-back-to-a-fail")
    assert "a" in runs
    assert "join" not in runs
    assert "downstream" not in runs


def _loop_default_exit_join_graph() -> dict[str, Any]:
    """Loop branch ``a`` exits through its default target ``join`` beside branch ``b``."""
    return {
        "nodes": [
            {"id": "source", "role": None},
            {"id": "a", "role": None},
            {"id": "b", "role": None},
            {"id": "join", "role": None},
            {"id": "downstream", "role": None},
        ],
        "edges": [
            {"source": "source", "target": "a", "type": "normal"},
            {"source": "source", "target": "b", "type": "normal"},
            {
                "source": "a",
                "target": "a",
                "type": "loop",
                "max_iterations": 3,
                "default_target": "join",
            },
            {"source": "b", "target": "join", "type": "normal"},
            {"source": "join", "target": "downstream", "type": "normal"},
        ],
    }


def _assert_join_after_last_iteration(runs: list[str], loop_node: str) -> None:
    last_iteration = max(index for index, run in enumerate(runs) if run == loop_node)
    assert runs.index("join") > last_iteration
    assert runs.index("downstream") > runs.index("join")


async def test_loop_default_exit_join_passing_barrier_on_loop_node_runs_join_once_after_exit() -> None:
    """Critical 1: a loop default-exit join waits for the loop to exit."""
    runs: list[str] = []
    check = _check_def("a")
    compiled = _compile(
        _loop_default_exit_join_graph(),
        check_defs={"a": [check]},
        runs=runs,
        verdicts={"a": PASSING_PATTERN},
    )
    await _run_compiled(compiled, thread_id="loop-default-exit-a-pass")
    assert runs.count("a") == 3
    assert runs.count("b") == 1
    assert runs.count("join") == 1
    assert runs.count("downstream") == 1
    _assert_join_after_last_iteration(runs, "a")


async def test_loop_default_exit_join_passing_barrier_on_sibling_runs_join_once_after_exit() -> None:
    """Critical 1: a barrier on the sibling branch still waits for the loop exit."""
    runs: list[str] = []
    check = _check_def("b")
    compiled = _compile(
        _loop_default_exit_join_graph(),
        check_defs={"b": [check]},
        runs=runs,
        verdicts={"b": PASSING_PATTERN},
    )
    await _run_compiled(compiled, thread_id="loop-default-exit-b-pass")
    assert runs.count("a") == 3
    assert runs.count("b") == 1
    assert runs.count("join") == 1
    assert runs.count("downstream") == 1
    _assert_join_after_last_iteration(runs, "a")


async def test_loop_default_exit_join_failing_barrier_on_loop_node_blocks_join_and_downstream() -> None:
    """Critical 1: a failing barrier on the final loop iteration stops join and downstream."""
    runs: list[str] = []
    check = _check_def("a")
    compiled = _compile_with_call_aware_stub(
        _loop_default_exit_join_graph(),
        check_defs={"a": [check]},
        runs=runs,
        verdict_on_call={("a", 3): FAILING_VERDICT},
    )
    with pytest.raises(CheckBlockedError):
        await _run_compiled(compiled, thread_id="loop-default-exit-a-fail")
    assert runs.count("a") == 3
    assert runs.count("b") == 1
    assert "join" not in runs
    assert "downstream" not in runs


async def test_loop_default_exit_join_failing_barrier_on_sibling_blocks_join_and_downstream() -> None:
    """Critical 1: a failing barrier on the sibling branch stops join and downstream."""
    runs: list[str] = []
    check = _check_def("b")
    compiled = _compile_with_call_aware_stub(
        _loop_default_exit_join_graph(),
        check_defs={"b": [check]},
        runs=runs,
        verdict_on_call={("b", 1): FAILING_VERDICT},
    )
    with pytest.raises(CheckBlockedError):
        await _run_compiled(compiled, thread_id="loop-default-exit-b-fail")
    assert "b" in runs
    assert "join" not in runs
    assert "downstream" not in runs


def _loop_default_exit_into_looping_join_graph() -> dict[str, Any]:
    """Loop branch ``a`` exits into a convergence join that itself loops back."""
    return {
        "nodes": [
            {"id": "start", "role": None},
            {"id": "a", "role": None},
            {"id": "b", "role": None},
            {"id": "join", "role": None},
            {"id": "downstream", "role": None},
        ],
        "edges": [
            {"source": "start", "target": "a", "type": "normal"},
            {"source": "start", "target": "b", "type": "normal"},
            {
                "source": "a",
                "target": "a",
                "type": "loop",
                "max_iterations": 2,
                "default_target": "join",
            },
            {"source": "b", "target": "join", "type": "normal"},
            {
                "source": "join",
                "target": "join",
                "type": "loop",
                "max_iterations": 2,
                "default_target": "downstream",
            },
        ],
    }


def _assert_looping_join_rearmed_after_loop_exit(runs: list[str]) -> None:
    assert runs.count("a") == 2
    assert runs.count("b") == 1
    assert runs.count("join") == 2
    assert runs.count("downstream") == 1
    last_a = max(index for index, run in enumerate(runs) if run == "a")
    join_indexes = [index for index, run in enumerate(runs) if run == "join"]
    assert min(join_indexes) > last_a
    assert max(index for index, run in enumerate(runs) if run == "downstream") > max(join_indexes)


async def test_loop_default_exit_into_looping_join_passing_barrier_on_loop_rearms_join() -> None:
    """Critical 1: a loop-revisited join re-arms after a sibling loop's exit."""
    runs: list[str] = []
    check = _check_def("a")
    compiled = _compile(
        _loop_default_exit_into_looping_join_graph(),
        check_defs={"a": [check]},
        runs=runs,
        verdicts={"a": PASSING_PATTERN},
    )
    await _run_compiled(compiled, thread_id="loop-exit-looping-join-a-pass")
    _assert_looping_join_rearmed_after_loop_exit(runs)


async def test_loop_default_exit_into_looping_join_passing_barrier_on_sibling_rearms_join() -> None:
    """Critical 1: a sibling barrier still lets the looping join re-arm after loop exit."""
    runs: list[str] = []
    check = _check_def("b")
    compiled = _compile(
        _loop_default_exit_into_looping_join_graph(),
        check_defs={"b": [check]},
        runs=runs,
        verdicts={"b": PASSING_PATTERN},
    )
    await _run_compiled(compiled, thread_id="loop-exit-looping-join-b-pass")
    _assert_looping_join_rearmed_after_loop_exit(runs)


async def test_loop_default_exit_into_looping_join_failing_barrier_on_final_iteration_blocks_join() -> None:
    """Critical 1: a failing barrier on the loop's final iteration stops join/downstream."""
    runs: list[str] = []
    check = _check_def("a")
    compiled = _compile_with_call_aware_stub(
        _loop_default_exit_into_looping_join_graph(),
        check_defs={"a": [check]},
        runs=runs,
        verdict_on_call={("a", 2): FAILING_VERDICT},
    )
    with pytest.raises(CheckBlockedError):
        await _run_compiled(compiled, thread_id="loop-exit-looping-join-a-fail")
    assert runs.count("a") == 2
    assert "join" not in runs
    assert "downstream" not in runs


async def test_loop_default_exit_into_looping_join_failing_barrier_on_sibling_blocks_join() -> None:
    """Critical 1: a failing sibling barrier stops the looping join and downstream."""
    runs: list[str] = []
    check = _check_def("b")
    compiled = _compile_with_call_aware_stub(
        _loop_default_exit_into_looping_join_graph(),
        check_defs={"b": [check]},
        runs=runs,
        verdict_on_call={("b", 1): FAILING_VERDICT},
    )
    with pytest.raises(CheckBlockedError):
        await _run_compiled(compiled, thread_id="loop-exit-looping-join-b-fail")
    assert runs.count("b") == 1
    assert "join" not in runs
    assert "downstream" not in runs


def _conditional_switch_loop_graph() -> dict[str, Any]:
    """A loop whose conditional branch switches between ``a`` and ``b`` across iterations."""
    return {
        "nodes": [
            {"id": "start", "role": None},
            {"id": "cond", "role": None},
            {"id": "a", "role": None},
            {"id": "b", "role": None},
            {"id": "join", "role": None},
            {"id": "downstream", "role": None},
        ],
        "edges": [
            {"source": "start", "target": "cond", "type": "normal"},
            {
                "source": "cond",
                "target": "a",
                "type": "conditional",
                "condition_expression": "route == 'a'",
                "default_target": "a",
            },
            {
                "source": "cond",
                "target": "b",
                "type": "conditional",
                "condition_expression": "route == 'b'",
                "default_target": "b",
            },
            {"source": "a", "target": "join", "type": "normal"},
            {"source": "b", "target": "join", "type": "normal"},
            {
                "source": "join",
                "target": "cond",
                "type": "loop",
                "max_iterations": 3,
                "default_target": "downstream",
            },
        ],
    }


async def test_conditional_switch_loop_join_runs_each_iteration_with_barrier_on_a() -> None:
    """Critical 2: a branch switched off after iteration 1 does not truncate the loop."""
    runs: list[str] = []
    check = _check_def("a")
    compiled = _compile_with_call_aware_stub(
        _conditional_switch_loop_graph(),
        check_defs={"a": [check]},
        runs=runs,
        routes_by_call={1: "a", 2: "b", 3: "b"},
    )
    await _run_compiled(compiled, thread_id="conditional-switch-loop-a-pass")
    assert runs == ["start", "cond", "a", "join", "cond", "b", "join", "cond", "b", "join", "downstream"]


async def test_conditional_switch_loop_join_runs_each_iteration_with_barrier_on_cond() -> None:
    """Critical 2: a barrier on the condition node still joins every iteration."""
    runs: list[str] = []
    check = _check_def("cond")
    compiled = _compile_with_call_aware_stub(
        _conditional_switch_loop_graph(),
        check_defs={"cond": [check]},
        runs=runs,
        routes_by_call={1: "a", 2: "b", 3: "b"},
    )
    await _run_compiled(compiled, thread_id="conditional-switch-loop-cond-pass")
    assert runs == ["start", "cond", "a", "join", "cond", "b", "join", "cond", "b", "join", "downstream"]


async def test_conditional_switch_loop_failing_barrier_on_cond_final_iteration_blocks_join_and_downstream() -> None:
    """Critical 2: a failing cond barrier on the final iteration blocks join and downstream."""
    runs: list[str] = []
    check = _check_def("cond")
    compiled = _compile_with_call_aware_stub(
        _conditional_switch_loop_graph(),
        check_defs={"cond": [check]},
        runs=runs,
        routes_by_call={1: "a", 2: "b", 3: "b"},
        verdict_on_call={("cond", 3): FAILING_VERDICT},
    )
    with pytest.raises(CheckBlockedError):
        await _run_compiled(compiled, thread_id="conditional-switch-loop-cond-fail")
    assert runs == ["start", "cond", "a", "join", "cond", "b", "join", "cond"]
    assert "downstream" not in runs


async def test_conditional_switch_loop_failing_barrier_on_a_final_iteration_blocks_join_and_downstream() -> None:
    """Critical 2: a failing branch barrier on the final iteration blocks join and downstream."""
    runs: list[str] = []
    check = _check_def("a")
    compiled = _compile_with_call_aware_stub(
        _conditional_switch_loop_graph(),
        check_defs={"a": [check]},
        runs=runs,
        routes_by_call={1: "a", 2: "b", 3: "a"},
        verdict_on_call={("a", 2): FAILING_VERDICT},
    )
    with pytest.raises(CheckBlockedError):
        await _run_compiled(compiled, thread_id="conditional-switch-loop-a-fail")
    assert runs == ["start", "cond", "a", "join", "cond", "b", "join", "cond", "a"]
    assert "downstream" not in runs


def _skipped_branch_loop_join_graph() -> dict[str, Any]:
    """A conditional skips a branch that loops before converging on the join."""
    return {
        "nodes": [
            {"id": "cond", "role": None},
            {"id": "plain", "role": None},
            {"id": "loopy", "role": None},
            {"id": "join", "role": None},
            {"id": "downstream", "role": None},
        ],
        "edges": [
            {
                "source": "cond",
                "target": "plain",
                "type": "conditional",
                "condition_expression": "route == 'plain'",
                "default_target": "plain",
            },
            {
                "source": "cond",
                "target": "loopy",
                "type": "conditional",
                "condition_expression": "route == 'loopy'",
                "default_target": "plain",
            },
            {"source": "plain", "target": "join", "type": "normal"},
            {
                "source": "loopy",
                "target": "loopy",
                "type": "loop",
                "max_iterations": 2,
                "default_target": "join",
            },
            {"source": "join", "target": "downstream", "type": "normal"},
        ],
    }


async def test_conditional_skipped_branch_with_loop_still_runs_join_and_downstream() -> None:
    """A skipped conditional branch containing a loop must not leave the join pending."""
    runs: list[str] = []
    check = _check_def("cond")
    compiled = _compile(
        _skipped_branch_loop_join_graph(),
        check_defs={"cond": [check]},
        runs=runs,
        verdicts={"cond": PASSING_PATTERN},
        state_fields={"cond": {"route": "plain"}},
    )
    await _run_compiled(compiled, thread_id="conditional-skip-loop-join")
    assert "plain" in runs
    assert "loopy" not in runs
    assert runs.count("join") == 1
    assert runs.count("downstream") == 1


async def test_conditional_chosen_branch_with_loop_still_runs_join_and_downstream() -> None:
    """The chosen loop branch still iterates to its exit before the join runs."""
    runs: list[str] = []
    check = _check_def("cond")
    compiled = _compile(
        _skipped_branch_loop_join_graph(),
        check_defs={"cond": [check]},
        runs=runs,
        verdicts={"cond": PASSING_PATTERN},
        state_fields={"cond": {"route": "loopy"}},
    )
    await _run_compiled(compiled, thread_id="conditional-take-loop-join")
    assert runs.count("loopy") == 2
    assert "plain" not in runs
    assert runs.count("join") == 1
    assert runs.count("downstream") == 1
    assert runs.index("join") > max(index for index, run in enumerate(runs) if run == "loopy")


# ---------------------------------------------------------------------------
# Join-waiter window tracking helpers
# ---------------------------------------------------------------------------


def _join_topology(
    *,
    status_parents: dict[str, tuple[str, ...]] | None = None,
    relay_owner: dict[str, str] | None = None,
    relays_by_owner: dict[str, tuple[str, ...]] | None = None,
    loop_counter_owners: frozenset[str] = frozenset(),
    loop_exit_relays: dict[str, str] | None = None,
) -> _JoinTopology:
    return _JoinTopology(
        status_parents=status_parents or {},
        relay_owner=relay_owner or {},
        relays_by_owner=relays_by_owner or {},
        loop_counter_owners=loop_counter_owners,
        loop_exit_relays=loop_exit_relays or {},
    )


async def test_wrap_node_completion_handles_none_scalar_and_existing_marker() -> None:
    none_wrapped = _wrap_node_completion("n", lambda _state: None)
    assert await none_wrapped({}) == {_COMPLETED_NODES_KEY: ["n"]}
    scalar_wrapped = _wrap_node_completion("n", lambda _state: "scalar")
    assert await scalar_wrapped({}) == "scalar"
    dict_wrapped = _wrap_node_completion("n", lambda _state: {_COMPLETED_NODES_KEY: "stale", "output": {}})
    assert await dict_wrapped({}) == {_COMPLETED_NODES_KEY: ["n"], "output": {}}


def test_completed_sequence_normalises_supported_shapes() -> None:
    assert _completed_sequence({_COMPLETED_NODES_KEY: ["a", "b"]}) == ["a", "b"]
    assert _completed_sequence({_COMPLETED_NODES_KEY: ("a",)}) == ["a"]
    assert _completed_sequence({_COMPLETED_NODES_KEY: {"a"}}) == ["a"]
    assert not _completed_sequence({})
    assert not _completed_sequence({_COMPLETED_NODES_KEY: "not-a-sequence"})


def test_window_route_status_memoises_and_reports_an_uninhabited_cycle_as_inactive() -> None:
    memo: dict[str, str] = {}
    topology = _join_topology(status_parents={"a": ("b",), "b": ("a",)})
    assert _window_route_status("a", [], 0, topology, memo, set()) == _ROUTE_INACTIVE
    assert memo["a"] == _ROUTE_INACTIVE
    assert _window_route_status("a", [], 0, topology, memo, set()) == _ROUTE_INACTIVE


def test_window_route_status_treats_a_loop_back_chain_as_inactive_when_skipped() -> None:
    topology = _join_topology(
        status_parents={
            "loopy": ("relay_branch", "relay_back"),
            "counter": ("loopy",),
        },
        relay_owner={
            "relay_branch": "cond",
            "relay_taken": "cond",
            "relay_back": "counter",
            "relay_exit": "counter",
        },
        relays_by_owner={
            "cond": ("relay_branch", "relay_taken"),
            "counter": ("relay_back", "relay_exit"),
        },
        loop_counter_owners=frozenset({"counter"}),
        loop_exit_relays={"relay_exit": "join"},
    )
    sequence = ["cond", "relay_taken"]
    assert _window_route_status("relay_exit", sequence, 0, topology, {}, set()) == _ROUTE_INACTIVE


def test_window_route_status_propagates_an_inactive_owner_to_its_relay() -> None:
    topology = _join_topology(
        status_parents={"branch": ("relay_b",), "owner": ("branch",)},
        relay_owner={"relay_a": "router", "relay_b": "router", "relay": "owner"},
        relays_by_owner={"router": ("relay_a", "relay_b"), "owner": ("relay",)},
    )
    status = _window_route_status("relay", ["router", "relay_a"], 0, topology, {}, set())
    assert status == _ROUTE_INACTIVE


def test_window_route_status_handles_root_nodes_before_and_outside_window() -> None:
    topology = _join_topology()
    assert _window_route_status("root", ["root"], 1, topology, {}, set()) == _ROUTE_INACTIVE
    assert _window_route_status("orphan", [], 0, topology, {}, set()) == _ROUTE_PENDING


def test_join_activation_ready_requires_incoming_preds() -> None:
    topology = _join_topology()
    ready = _join_activation_ready((), ("trigger",), (), (), topology, ["target", "trigger"], 0)
    assert ready is False


def test_join_activation_ready_treats_exited_loop_relay_as_static_completed_path() -> None:
    topology = _join_topology(
        relay_owner={"exit_a": "counter_a"},
        loop_counter_owners=frozenset({"counter_a"}),
        loop_exit_relays={"exit_a": "target"},
    )
    sequence = ["exit_a", "target", "loop_back"]
    ready = _join_activation_ready(
        ("exit_a",),
        ("loop_back",),
        (),
        ("exit_a",),
        topology,
        sequence,
        1,
    )
    assert ready is True


def test_join_activation_ready_requires_fresh_exit_while_loop_counter_active() -> None:
    topology = _join_topology(
        relay_owner={"exit_a": "counter_a"},
        loop_counter_owners=frozenset({"counter_a"}),
        loop_exit_relays={"exit_a": "target"},
    )
    sequence = ["exit_a", "target", "loop_back", "counter_a"]
    ready = _join_activation_ready(
        ("exit_a",),
        ("loop_back",),
        (),
        ("exit_a",),
        topology,
        sequence,
        1,
    )
    assert ready is False


def test_join_activation_ready_accepts_fresh_exit_from_active_loop() -> None:
    topology = _join_topology(
        relay_owner={"exit_a": "counter_a"},
        loop_counter_owners=frozenset({"counter_a"}),
        loop_exit_relays={"exit_a": "target"},
    )
    sequence = ["target", "counter_a", "loop_back", "exit_a"]
    ready = _join_activation_ready(
        ("exit_a",),
        ("loop_back",),
        (),
        ("exit_a",),
        topology,
        sequence,
        0,
    )
    assert ready is True


def test_join_activation_ready_treats_unowned_completed_loop_relay_as_static() -> None:
    topology = _join_topology()
    sequence = ["exit_a", "target", "loop_back"]
    ready = _join_activation_ready(
        ("exit_a",),
        ("loop_back",),
        (),
        ("exit_a",),
        topology,
        sequence,
        1,
    )
    assert ready is True


async def test_join_wait_suppresses_duplicate_dispatch_before_target_completes() -> None:
    topology = _join_topology()
    wait_id = "__join_wait_target"
    wait_fn = _make_join_wait_fn(wait_id, "target", ("pred",), (), (), (), topology)
    result = await wait_fn(
        {
            _COMPLETED_NODES_KEY: ["target"],
            f"__join_wait_dispatched_{wait_id}": 2,
        }
    )
    assert result == {f"__join_wait_signal_{wait_id}": False}


def test_join_graph_adjacencies_ignores_end_edges() -> None:
    graph: StateGraph[Any] = StateGraph(dict)
    graph.add_node("a", lambda _state: {})
    graph.add_node("b", lambda _state: {})
    graph.add_edge("a", "b")
    graph.add_edge("a", END)
    parents, _acyclic, _full = _join_graph_adjacencies(graph, _CompileTrace())
    assert parents == {"b": ("a",)}


def test_join_waiter_preds_returns_none_without_a_barrier_descendant() -> None:
    result = _join_waiter_preds("join", ("pred-a", "pred-b"), set(), {}, set(), {})
    assert result is None


async def test_install_router_relays_a_list_of_chosen_targets() -> None:
    runs: list[str] = []

    def _merge_state(left: dict[str, Any], right: dict[str, Any]) -> dict[str, Any]:
        return {**left, **right}

    graph: StateGraph[Any] = StateGraph(Annotated[dict[str, Any], _merge_state])
    graph.add_node("source", lambda _state: {})
    graph.add_node("a", lambda _state: runs.append("a") or {})
    graph.add_node("b", lambda _state: runs.append("b") or {})
    trace = _CompileTrace()
    target_ids: set[str] = set()
    _install_router(graph, "source", lambda _state: ["a", "b"], ["a", "b"], target_ids, trace)
    graph.set_entry_point("source")
    compiled = graph.compile()
    await compiled.ainvoke({})
    assert sorted(runs) == ["a", "b"]
    assert len(trace.relays_by_owner["source"]) == 2


# ---------------------------------------------------------------------------
# Terminal, retry, routing execution, and guardrail predicate
# ---------------------------------------------------------------------------


async def test_terminal_node_block_check_blocked_execution() -> None:
    graph = {"nodes": [{"id": "only", "role": None}], "edges": []}
    runs: list[str] = []
    check = _check_def("only")
    status, code = await _stream_graph_status(
        graph,
        {"only": [check]},
        runs=runs,
        verdicts={"only": FAILING_VERDICT},
    )
    assert status == "check_failed"
    assert code == "check.blocked"
    assert runs == ["only"]


async def test_retry_policy_failing_block_check_evaluated_once_and_no_successor() -> None:
    """A retry policy does not re-run the barrier's block check or let the
    successor start on failure."""
    graph = {
        "nodes": [{"id": "source", "role": None}, {"id": "next", "role": None}],
        "edges": [{"source": "source", "target": "next", "type": "normal"}],
    }
    runs: list[str] = []
    check = _check_def("source")
    evaluations: list[str] = []
    real = CheckEngine.evaluate_result

    def _spy(self: CheckEngine, target: Any, check_def: Any, **kwargs: Any) -> Any:
        evaluations.append(str(check_def.name))
        return real(self, target, check_def, **kwargs)

    with patch.object(CheckEngine, "evaluate_result", _spy):
        status, code = await _stream_graph_status(
            graph,
            {"source": [check]},
            runs=runs,
            verdicts={"source": FAILING_VERDICT},
            pipeline_retry_policy={"on": ["failure"], "max_retries": 2},
        )
    assert status == "check_failed"
    assert code == "check.blocked"
    assert runs == ["source"]
    assert evaluations == ["must-pass"]


async def test_retried_source_succeeds_then_barrier_evaluates_once() -> None:
    """A source that fails once and retries to success reaches the barrier once
    and lets the successor run."""
    graph = {
        "nodes": [{"id": "source", "role": None}, {"id": "next", "role": None}],
        "edges": [{"source": "source", "target": "next", "type": "normal"}],
    }
    attempts: list[str] = []
    evaluations: list[str] = []
    real = CheckEngine.evaluate_result

    def _spy(self: CheckEngine, target: Any, check_def: Any, **kwargs: Any) -> Any:
        evaluations.append(str(check_def.name))
        return real(self, target, check_def, **kwargs)

    def _factory(node_def: dict[str, Any], **_kwargs: Any) -> Any:
        node_id = str(node_def["id"])
        count = {"n": 0}

        async def _fn(_state: dict[str, Any]) -> dict[str, Any]:
            attempts.append(node_id)
            count["n"] += 1
            if node_id == "source" and count["n"] == 1:
                raise TimeoutError("transient source timeout")
            verdict = PASSING_PATTERN if node_id == "source" else "ok"
            return {
                "output": {"verdict": verdict},
                "artifacts": [
                    {
                        "node_id": node_id,
                        "status": "completed",
                        "output": {"verdict": verdict},
                    }
                ],
            }

        _fn.__name__ = node_id
        return _fn

    check = _check_def("source")
    with (
        patch("farna.core.pipeline_engine.graph_cache.make_node_fn", new=_factory),
        patch.object(CheckEngine, "evaluate_result", _spy),
    ):
        compiled = build_graph_from_json(
            copy.deepcopy(graph),
            check_definitions_by_node={"source": [check]},
            pipeline_retry_policy={"on": ["failure", "timeout"], "max_retries": 2},
        )
        compiled.checkpointer = InMemorySaver()
        await _run_compiled(compiled, thread_id="retried-source-passing")

    assert attempts == ["source", "source", "next"]
    assert evaluations == ["must-pass"]


@pytest.mark.parametrize(
    ("name", "graph"),
    [
        (
            "router",
            {
                "nodes": [
                    {"id": "first", "role": None},
                    {
                        "id": "source",
                        "node_type": "router",
                        "router_config": {"rules": [{"default": True, "target": "next"}]},
                    },
                    {"id": "next", "role": None},
                ],
                "edges": [
                    {"source": "first", "target": "source", "type": "normal"},
                    {"source": "source", "target": "next", "type": "normal"},
                ],
            },
        ),
        (
            "conditional",
            {
                "nodes": [{"id": "source", "role": None}, {"id": "next", "role": None}],
                "edges": [
                    {
                        "source": "source",
                        "target": "next",
                        "type": "conditional",
                        "condition_expression": "verdict == 'never'",
                        "default_target": "next",
                    }
                ],
            },
        ),
        (
            "loop",
            {
                "nodes": [{"id": "source", "role": None}, {"id": "next", "role": None}],
                "edges": [
                    {"source": "source", "target": "next", "type": "normal"},
                    {
                        "source": "source",
                        "target": "next",
                        "type": "loop",
                        "max_iterations": 2,
                        "condition_expression": "false",
                        "default_target": "next",
                    },
                ],
            },
        ),
        (
            "llm",
            {
                "nodes": [
                    {"id": "source", "role": None, "routing_mode": "llm", "default_target": "next"},
                    {"id": "next", "role": None},
                ],
                "edges": [{"source": "source", "target": "next", "type": "normal"}],
            },
        ),
    ],
)
async def test_routing_branches_failing_barrier_block_execution(name: str, graph: dict[str, Any]) -> None:
    """Router/conditional/loop/LLM routes all sit behind the barrier at run time."""
    runs: list[str] = []
    check = _check_def("source")
    status, code = await _stream_graph_status(
        graph,
        {"source": [check]},
        runs=runs,
        verdicts={"source": FAILING_VERDICT},
    )
    assert status == "check_failed", name
    assert code == "check.blocked", name
    if name == "router":
        assert runs == ["first"], name
    else:
        assert runs == ["source"], name
    assert "next" not in runs, name


def test_barrier_predicate_ignores_guardrail_and_human_governed_blocks() -> None:
    """The shared predicate ignores guardrail-typed and human-governed defs so
    neither an automated barrier nor a logged guardrail-skip warning is produced."""
    guardrail = _check_def("source", name="guardrail", failure_behaviour="block")
    guardrail.check_type = "guardrail"
    human = _check_def("source", name="human-block", failure_behaviour="block")
    human.policy_gate_evaluation_mode = "human"
    regex_block = _check_def("source", name="regex-block", failure_behaviour="block")

    from farna.core.pipeline_engine.check_persist_order import is_blocking_check_dto

    assert not is_blocking_check_dto(guardrail)
    assert not is_blocking_check_dto(human)
    assert is_blocking_check_dto(regex_block)

    barrier = make_check_barrier_fn(
        "source",
        check_definitions=[guardrail, human, regex_block],
        node_type_map={"source": "agent"},
    )
    evaluated: list[str] = []
    real = CheckEngine.evaluate_result

    def _spy(self: CheckEngine, target: Any, check_def: Any, **kwargs: Any) -> Any:
        evaluated.append(str(check_def.name))
        return real(self, target, check_def, **kwargs)

    import asyncio

    async def _run() -> Any:
        with patch.object(CheckEngine, "evaluate_result", _spy):
            return await barrier(
                {
                    "artifacts": [
                        {
                            "node_id": "source",
                            "status": "completed",
                            "output": {"verdict": PASSING_PATTERN},
                        }
                    ]
                }
            )

    result = asyncio.run(_run())
    assert not result
    assert evaluated == ["regex-block"]
