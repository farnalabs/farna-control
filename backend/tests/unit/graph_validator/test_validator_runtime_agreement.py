"""FAR-3212: the graph validator accepts exactly what the runtime can compile.

The validator is the type checker for every pipeline. A graph it accepts but the
runtime cannot run fails at run time instead of at save time, which is the exact
shape of the incident that motivated this ticket (an edge field dropped on the
write and snapshot paths, accepted by the API, then every run failing on a
missing condition expression).

These tests drive the property over the graph GRAMMAR the product actually
persists — the canonical ``source`` / ``target`` / ``type`` edge shape that
``db.crud.pipeline_snapshot._load_pipeline_and_edges`` and the save route's
``_edge_data_to_validator`` both emit — rather than hand-picked examples:

1. Completeness (useful direction): a graph generated from the valid grammar is
   always ACCEPTED by the validator. Hand-written tests never see a false
   rejection because people write around them.
2. Soundness + agreement: every accepted graph COMPILES through the single
   runtime compile point, ``graph_cache.build_graph_from_json``, and satisfies
   the structural invariants (edge endpoints exist, edge types legal, condition
   edges carry an expression, every node reachable from the entry).
3. Mutation detection: each single-structure corruption is REJECTED with a
   *specific* error code, not a generic failure — asserting on the code is what
   makes a future regression diagnosable.

Mutation codes proven here (the validator's error-code vocabulary):
``TOPOLOGY_UNKNOWN_SOURCE`` / ``TOPOLOGY_UNKNOWN_TARGET`` (delete a node,
retarget an edge), ``CONDITION_MISSING_EXPRESSION`` (drop a condition),
``GRAPH_DUPLICATE_NODE_ID`` (duplicate an id), ``SCHEMA_INCOMPATIBLE`` (an edge
whose producer schema is not the consumer's schema).
"""

from __future__ import annotations

import copy
import random
from typing import Any

import pytest

from farna.core.graph_validator import GraphValidator
from farna.core.pipeline_engine.graph_cache import build_graph_from_json
from tests.unit.graph_validator._helpers import codes_of, session_returning

# Seed range: 4 seeds per generated shape (shape = seed % 4) — enough to cover
# every shape with every small-size permutation the generator draws.
SEEDS = range(16)

# A fixed two-node chain used as the base for the mutation tests.
A = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
B = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
C = "cccccccc-cccc-4ccc-8ccc-cccccccccccc"
FOREIGN = "dddddddd-dddd-4ddd-8ddd-dddddddddddd"


# ---------------------------------------------------------------------------
# Graph generator over the valid grammar
# ---------------------------------------------------------------------------


def _node(nid: str) -> dict[str, Any]:
    return {"id": nid, "node_type": "agent"}


def _build_graph(seed: int) -> dict[str, Any]:
    """Generate a well-formed graph from the valid grammar.

    Shapes (all within ``GraphValidator.MAX_NESTING_DEPTH`` = 3):

    * chain      — 2..4 nodes wired linearly with ``normal`` edges.
    * fan-out    — one entry fanning out to 2..3 ``normal`` targets.
    * conditional — one entry splitting to two ``conditional`` targets, each
      with a valid JMESPath ``condition_expression``.
    * two-step   — a ``normal`` hop then a ``conditional`` split (depth 2).

    Node ids are derived from the seed so a failing case is exactly
    reproducible.
    """

    rng = random.Random(seed)
    shape = seed % 4

    def nid(i: int) -> str:
        return f"{seed:08x}-0000-4000-8000-{i:012x}"

    if shape == 0:
        count = rng.randint(2, 4)
        nodes = [_node(nid(i)) for i in range(count)]
        edges = [{"source": nid(i), "target": nid(i + 1), "type": "normal"} for i in range(count - 1)]
    elif shape == 1:
        targets = rng.randint(2, 3)
        nodes = [_node(nid(i)) for i in range(targets + 1)]
        edges = [{"source": nid(0), "target": nid(i), "type": "normal"} for i in range(1, targets + 1)]
    elif shape == 2:
        nodes = [_node(nid(i)) for i in range(3)]
        edges = [
            {"source": nid(0), "target": nid(1), "type": "conditional", "condition_expression": "status == 'ok'"},
            {"source": nid(0), "target": nid(2), "type": "conditional", "condition_expression": "status != 'ok'"},
        ]
    else:
        nodes = [_node(nid(i)) for i in range(4)]
        edges = [
            {"source": nid(0), "target": nid(1), "type": "normal"},
            {"source": nid(1), "target": nid(2), "type": "conditional", "condition_expression": "decision == 'apply'"},
            {"source": nid(1), "target": nid(3), "type": "conditional", "condition_expression": "decision != 'apply'"},
        ]
    return {"nodes": nodes, "edges": edges}


def _base_chain() -> dict[str, Any]:
    """The two-node normal chain the mutation tests corrupt."""
    return {"nodes": [_node(A), _node(B)], "edges": [{"source": A, "target": B, "type": "normal"}]}


async def _validate(graph: dict[str, Any]):
    return await GraphValidator().validate_definition(graph, session_returning([]))


def _assert_sound(graph: dict[str, Any]) -> None:
    """Assert the structural invariants an accepted graph must satisfy."""

    node_ids = {n["id"] for n in graph["nodes"]}
    targets = {e["target"] for e in graph["edges"]}
    entries = [nid for nid in node_ids if nid not in targets]

    assert len(entries) == 1  # single entry point

    adjacency: dict[str, list[str]] = {nid: [] for nid in node_ids}
    for edge in graph["edges"]:
        assert edge["source"] in node_ids  # every edge endpoint exists
        assert edge["target"] in node_ids
        assert edge["type"] in {"normal", "conditional"}  # legal type for its endpoints
        if edge["type"] == "conditional":
            expression = edge.get("condition_expression")
            assert isinstance(expression, str)
            assert expression.strip()
        adjacency[edge["source"]].append(edge["target"])

    visited: set[str] = set()
    stack = [entries[0]]
    while stack:
        current = stack.pop()
        if current in visited:
            continue
        visited.add(current)
        stack.extend(adjacency[current])
    assert visited == node_ids  # every node reachable from the entry


# ---------------------------------------------------------------------------
# Property 2 — completeness: generated graphs are always accepted
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("seed", SEEDS)
async def test_every_generated_graph_is_accepted(seed: int):
    """A graph from the valid grammar is never falsely rejected."""
    result = await _validate(_build_graph(seed))

    assert result.is_valid
    assert not {issue.code for issue in result.issues if issue.severity == "error"}


# ---------------------------------------------------------------------------
# Properties 1 + 4 — soundness and runtime agreement
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("seed", SEEDS)
async def test_every_generated_graph_compiles_on_the_runtime(seed: int):
    """Anything the validator accepts, the runtime compiler accepts on the same input."""
    graph = _build_graph(seed)

    result = await _validate(graph)
    assert result.is_valid

    compiled = build_graph_from_json(graph)
    assert compiled is not None


@pytest.mark.parametrize("seed", SEEDS)
async def test_every_accepted_graph_is_structurally_sound(seed: int):
    """The accepted graphs satisfy every soundness invariant.

    Endpoints exist, edge types are legal, condition edges carry an expression,
    and every node is reachable from the single entry point.
    """
    graph = _build_graph(seed)

    result = await _validate(graph)
    assert result.is_valid

    _assert_sound(graph)


# ---------------------------------------------------------------------------
# Property 3 — mutation detection with specific codes
# ---------------------------------------------------------------------------


async def test_deleting_a_referenced_target_node_is_rejected():
    """Removing a node an edge still targets fails with TOPOLOGY_UNKNOWN_TARGET."""
    graph = _base_chain()
    graph["nodes"] = [n for n in graph["nodes"] if n["id"] != B]

    result = await _validate(graph)

    assert not result.is_valid
    assert "TOPOLOGY_UNKNOWN_TARGET" in codes_of(result)


async def test_deleting_a_referenced_source_node_is_rejected():
    """Removing a node an edge still sources from fails with TOPOLOGY_UNKNOWN_SOURCE."""
    graph = _base_chain()
    graph["nodes"] = [n for n in graph["nodes"] if n["id"] != A]

    result = await _validate(graph)

    assert not result.is_valid
    assert "TOPOLOGY_UNKNOWN_SOURCE" in codes_of(result)


async def test_retargeting_an_edge_to_a_missing_node_is_rejected():
    """Pointing an edge at a node that does not exist fails with TOPOLOGY_UNKNOWN_TARGET."""
    graph = _base_chain()
    graph["edges"][0]["target"] = FOREIGN

    result = await _validate(graph)

    assert not result.is_valid
    assert "TOPOLOGY_UNKNOWN_TARGET" in codes_of(result)


async def test_removing_a_condition_expression_is_rejected():
    """A conditional edge without an expression fails with CONDITION_MISSING_EXPRESSION."""
    graph = {
        "nodes": [_node(A), _node(B), _node(C)],
        "edges": [
            {"source": A, "target": B, "type": "conditional", "condition_expression": "status == 'ok'"},
            {"source": A, "target": C, "type": "conditional"},
        ],
    }

    result = await _validate(graph)

    assert not result.is_valid
    assert "CONDITION_MISSING_EXPRESSION" in codes_of(result)


async def test_duplicating_a_node_id_is_rejected():
    """A repeated node id fails with GRAPH_DUPLICATE_NODE_ID."""
    graph = _base_chain()
    graph["nodes"].append(_node(B))

    result = await _validate(graph)

    assert not result.is_valid
    assert "GRAPH_DUPLICATE_NODE_ID" in codes_of(result)


async def test_edge_pointing_at_a_foreign_schema_is_rejected():
    """An edge whose producer schema is not the consumer's input schema fails with SCHEMA_INCOMPATIBLE."""
    graph = copy.deepcopy(_base_chain())
    graph["nodes"][0]["output_schema_pin"] = {"schema_id": A, "schema_version": "1.0"}
    graph["nodes"][1]["input_schema_pin"] = {"schema_id": B, "schema_version": "1.0"}

    result = await _validate(graph)

    assert not result.is_valid
    assert "SCHEMA_INCOMPATIBLE" in codes_of(result)
