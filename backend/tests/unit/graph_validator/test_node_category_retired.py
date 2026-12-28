"""Pin the retirement of the per-node ``node_category_id`` feature.

``node_category_id`` was a per-node field read by the graph validator's category
check, but no product surface ever wrote it. Every write path now drops it:

* The REST and MCP graph writes persist
  ``PipelineGraphNode.model_dump(mode="json")``, and ``PipelineGraphNode`` uses
  Pydantic's default ``extra="ignore"``, so a field the write model does not
  declare is dropped before it can be stored.
* The workflow import path bypasses ``PipelineGraphNode``, so it explicitly
  strips any node field outside the canonical runtime node field set
  (``workflow_import_export._strip_unknown_node_fields``) -- ``node_category_id``
  among them -- and discloses every drop in the import warnings.

So no product write path can persist ``node_category_id`` into a graph. A
pipeline stored *before* the retirement may still carry it: there the runtime
compiler rejects it as an unknown node field
(``graph_cache._reject_unknown_graph_fields``) so no invalid run is admitted.
Category deletion no longer scans pipeline graph JSON for the retired field --
the leftover value is inert legacy data, not a live delete-time guard. Because
no write path could ever store the field, the validator's category check and
its module were unreachable and have been removed.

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
from farna.core.workflow_import_export import _normalize_graph_nodes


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
    """The canonical node field set does not accept ``node_category_id``.

    The set lives in ``pipeline_engine.graph_node_fields`` and is consumed by
    both the runtime compiler (``_reject_unknown_graph_fields``) and the import
    strip, so a single definition governs both boundaries.
    """
    from farna.core.pipeline_engine.graph_node_fields import _GRAPH_NODE_FIELDS

    assert "node_category_id" not in _GRAPH_NODE_FIELDS


def test_validator_has_no_category_check() -> None:
    """The retired category check is gone from the validator."""
    assert not hasattr(GraphValidator, "_check_node_categories")


def test_category_validator_module_is_retired() -> None:
    """The category validator module no longer exists."""
    assert importlib.util.find_spec("farna.core.graph_validator.category_validator") is None


def test_delete_time_category_reference_scan_is_retired() -> None:
    """The delete-time graph scan and its exception are removed."""
    from farna.db.crud import node_category

    assert not hasattr(node_category, "node_category_in_use")
    assert not hasattr(node_category, "NodeCategoryInUseError")


def test_import_strips_node_category_id() -> None:
    """The workflow import path drops ``node_category_id`` before it can be stored.

    Import bypasses ``PipelineGraphNode``, so this is the path that could
    otherwise persist the retired field. ``_normalize_graph_nodes`` strips any
    node key outside the canonical runtime field set and records a warning.
    """
    warnings: list[str] = []
    nodes = _normalize_graph_nodes(
        {
            "graph_nodes_json": [
                {
                    "id": "11111111-1111-1111-1111-111111111111",
                    "node_type": "agent",
                    "agent_id": "33333333-3333-3333-3333-333333333333",
                    "node_category_id": "22222222-2222-2222-2222-222222222222",
                }
            ]
        },
        warnings,
    )
    assert "node_category_id" not in nodes[0]
    assert nodes[0]["agent_id"] == "33333333-3333-3333-3333-333333333333"
    assert len(warnings) == 1
    assert "node 11111111-1111-1111-1111-111111111111: node_category_id" in warnings[0]


def test_import_strips_other_unknown_fields_and_keeps_internal_keys() -> None:
    """Unknown public fields are stripped; underscore-prefixed engine keys survive."""
    warnings: list[str] = []
    nodes = _normalize_graph_nodes(
        {
            "graph_nodes_json": [
                {
                    "id": "n1",
                    "node_type": "agent",
                    "_resolved_model": "claude",
                    "bogus_field": True,
                }
            ]
        },
        warnings,
    )
    assert nodes[0] == {"id": "n1", "node_type": "agent", "_resolved_model": "claude"}
    assert len(warnings) == 1
    assert "node n1: bogus_field" in warnings[0]


def test_import_leaves_known_and_non_dict_entries_untouched() -> None:
    """A clean node and a non-dict entry pass through with no warning."""
    warnings: list[str] = []
    clean = {"id": "n1", "node_type": "agent", "agent_id": "33333333-3333-3333-3333-333333333333"}
    nodes = _normalize_graph_nodes({"graph_nodes_json": [clean, "not-a-dict"]}, warnings)
    assert nodes == [clean, "not-a-dict"]
    assert warnings == []


def test_import_non_list_graph_warns_and_returns_empty() -> None:
    """A non-list ``graph_nodes_json`` still warns and yields no nodes."""
    warnings: list[str] = []
    nodes = _normalize_graph_nodes({"graph_nodes_json": "not-a-list"}, warnings)
    assert nodes == []
    assert warnings == ["Pipeline 'graph_nodes_json' is not a list; nodes will be empty."]
