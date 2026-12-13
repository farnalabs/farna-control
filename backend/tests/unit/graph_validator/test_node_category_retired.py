"""Pin the retirement of the per-node ``node_category_id`` feature.

``node_category_id`` was a per-node field read by the graph validator's category
check, but no product surface ever wrote it. Both the REST graph write
(``_prepare_graph_write``) and the MCP full-graph write persist
``PipelineGraphNode.model_dump(mode="json")``, and ``PipelineGraphNode`` uses
Pydantic's default ``extra="ignore"``. A field the write model does not declare
can never reach the database, a snapshot, or the runtime compiler, so the
category check could only ever fire on a graph that bypassed the write path --
and such a graph is rejected as carrying an unknown node field by the runtime
compiler (``graph_cache._reject_unknown_graph_fields``). The validator's
category check and its module were therefore unreachable and have been removed.

Node categories remain a real feature as *definitions* (CRUD'd through
``/api/v1/node-categories`` and the admin UI). Only the per-node reference is
retired. If it is ever made a real feature, it must be added to the write model
AND to the canonical runtime node field set deliberately -- these assertions
force that choice by failing otherwise.
"""

from __future__ import annotations

import importlib.util

from farna.api.routes.pipelines import PipelineGraphNode, PipelineGraphUpdate
from farna.core.graph_validator import GraphValidator


def test_node_category_id_is_not_a_write_model_field() -> None:
    """The write model cannot carry ``node_category_id``, so no write persists it."""
    assert "node_category_id" not in PipelineGraphNode.model_fields


def test_write_model_drops_a_supplied_node_category_id() -> None:
    """A caller-supplied ``node_category_id`` is dropped before it can be stored.

    Both write paths persist ``model_dump(mode="json")`` of the validated node,
    so a field the model does not declare never reaches storage.
    """
    update = PipelineGraphUpdate.model_validate(
        {
            "nodes": [
                {
                    "id": "11111111-1111-1111-1111-111111111111",
                    "node_type": "agent",
                    "agent_id": "33333333-3333-3333-3333-333333333333",
                    "position": {"x": 0.0, "y": 0.0},
                    "node_category_id": "22222222-2222-2222-2222-222222222222",
                }
            ],
            "edges": [],
        }
    )
    dumped = update.nodes[0].model_dump(mode="json")
    assert "node_category_id" not in dumped


def test_node_category_id_is_not_in_the_canonical_runtime_node_field_set() -> None:
    """The runtime compiler's node field set does not accept ``node_category_id``.

    The field set lives in ``graph_validator._types`` and is re-exported through
    ``pipeline_engine.graph_cache`` (where it originally lived), so importing it
    from the compiler module stays stable across a relocation of its definition.
    """
    from farna.core.pipeline_engine.graph_cache import _GRAPH_NODE_FIELDS

    assert "node_category_id" not in _GRAPH_NODE_FIELDS


def test_validator_has_no_category_check() -> None:
    """The retired category check is gone from the validator."""
    assert not hasattr(GraphValidator, "_check_node_categories")


def test_category_validator_module_is_retired() -> None:
    """The category validator module no longer exists."""
    assert importlib.util.find_spec("farna.core.graph_validator.category_validator") is None
