"""FAR-2278: a manual node read via get_pipeline_graph must be writable back.

Library/template manual gates carry only an inline ``output_schema_json``.
The write-path guard accepts that form, so the MCP/REST structural validator
must too, otherwise read -> write of an unchanged graph fails.
"""

import copy
import uuid
from types import SimpleNamespace
from typing import Any

import pytest

from farna.api.mcp_server import _serialize_edges, _validate_graph_update
from farna.api.middleware.sensitive_mask import mask_pipeline_graph_node
from farna.core.library_service._seed_data import _PR_TEMPLATE_NODES
from farna.db.crud.pipeline import ManualNodeOutputSchemaError, enforce_manual_node_output_schemas


def _stored_graph() -> list[dict[str, Any]]:
    gate = copy.deepcopy(next(n for n in _PR_TEMPLATE_NODES if n["node_type"] == "manual"))
    gate["id"] = str(uuid.uuid4())
    return [gate]


def test_manual_node_with_inline_schema_round_trips_unchanged() -> None:
    stored = _stored_graph()
    read_back = [mask_pipeline_graph_node(n) for n in stored]

    assert _validate_graph_update(read_back, []) is None
    enforce_manual_node_output_schemas(read_back)


@pytest.mark.parametrize(
    "schema_field",
    [
        {"output_schema_id": str(uuid.uuid4())},
        {"output_schema_json": {"type": "object"}},
    ],
)
def test_manual_node_schema_forms_accepted(schema_field: dict[str, Any]) -> None:
    node = {"id": str(uuid.uuid4()), "node_type": "manual", "label": "Gate", "position": {"x": 0, "y": 0}}
    node.update(schema_field)

    assert _validate_graph_update([node], []) is None


def _schemaless_manual_node(node_id: str | None = None) -> dict[str, Any]:
    return {"id": node_id or str(uuid.uuid4()), "node_type": "manual", "label": "Gate", "position": {"x": 0, "y": 0}}


def test_schemaless_manual_node_passes_structural_validation() -> None:
    # FAR-2283: structural validation no longer owns the schema requirement;
    # the stored-graph-aware write guard does.
    assert _validate_graph_update([_schemaless_manual_node()], []) is None


def test_stored_schemaless_manual_node_written_back_unchanged_passes() -> None:
    stored = [_schemaless_manual_node()]

    assert enforce_manual_node_output_schemas(copy.deepcopy(stored), previous_nodes=stored) is None


def test_new_schemaless_manual_node_still_rejected() -> None:
    stored = [_schemaless_manual_node()]
    incoming = [*copy.deepcopy(stored), _schemaless_manual_node()]

    with pytest.raises(ManualNodeOutputSchemaError, match="requires an output schema"):
        enforce_manual_node_output_schemas(incoming, previous_nodes=stored)


def test_stripping_stored_schema_still_rejected() -> None:
    stored = _stored_graph()
    stripped = copy.deepcopy(stored)
    for key in ("output_schema_id", "output_schema_pin", "output_schema_json"):
        stripped[0].pop(key, None)

    with pytest.raises(ManualNodeOutputSchemaError, match="requires an output schema"):
        enforce_manual_node_output_schemas(stripped, previous_nodes=stored)


def test_schemaless_manual_node_replacing_non_manual_stored_node_rejected() -> None:
    node_id = str(uuid.uuid4())
    stored = [{"id": node_id, "node_type": "agent", "position": {"x": 0, "y": 0}}]

    with pytest.raises(ManualNodeOutputSchemaError, match="requires an output schema"):
        enforce_manual_node_output_schemas([_schemaless_manual_node(node_id)], previous_nodes=stored)


def test_schemaless_manual_node_without_stored_graph_rejected() -> None:
    with pytest.raises(ManualNodeOutputSchemaError, match="requires an output schema"):
        enforce_manual_node_output_schemas([_schemaless_manual_node()])


def test_edge_serialisation_round_trips_every_write_field() -> None:
    """FAR-2927: an MCP graph read must carry every edge field the write accepts.

    ``get_pipeline_graph`` -> edit -> ``update_pipeline_graph`` is a full-graph
    replace. Serialising only id/source/target/edge_type cleared a condition,
    HITL gate or failure policy on every MCP read-edit-write, so pin the full
    round-trip.
    """
    source_id = uuid.uuid4()
    target_id = uuid.uuid4()
    retry = {"max_attempts": 2, "backoff": 1.0, "on": ["error"]}
    retry_edge = SimpleNamespace(
        id=uuid.uuid4(),
        source_node_id=source_id,
        target_node_id=target_id,
        edge_type="normal",
        condition_expression=None,
        hitl_review_config=None,
        retry=retry,
        on_failure_target=None,
        source_port="out",
        target_port="in",
    )
    compensation_edge = SimpleNamespace(
        id=uuid.uuid4(),
        source_node_id=target_id,
        target_node_id=source_id,
        edge_type="conditional",
        condition_expression='status == "ok"',
        hitl_review_config={
            "label": "Review",
            "description": "A human confirms the change before it ships downstream.",
            "claim_expiry_minutes": 60,
        },
        retry=None,
        on_failure_target=str(target_id),
        source_port="out2",
        target_port="in2",
    )

    serialized = _serialize_edges([retry_edge, compensation_edge])

    assert serialized[0]["retry"] == retry
    assert serialized[0]["source_port"] == "out"
    assert serialized[1]["condition_expression"] == 'status == "ok"'
    assert serialized[1]["hitl_review_config"] is not None
    assert serialized[1]["on_failure_target"] == str(target_id)
    assert serialized[1]["source_port"] == "out2"
    assert serialized[1]["target_port"] == "in2"

    nodes = [{"id": str(node_id), "node_type": "agent", "agent_id": str(uuid.uuid4()), "position": {"x": 0, "y": 0}} for node_id in (source_id, target_id)]
    assert _validate_graph_update(nodes, serialized) is None


def test_loop_edge_serialisation_round_trips_loop_fields() -> None:
    """FAR-3651: an MCP graph read carries a loop edge's cap and exit target."""
    source_id = uuid.uuid4()
    target_id = uuid.uuid4()
    exit_id = uuid.uuid4()
    loop_edge = SimpleNamespace(
        id=uuid.uuid4(),
        source_node_id=source_id,
        target_node_id=target_id,
        edge_type="loop",
        condition_expression=None,
        hitl_review_config=None,
        retry=None,
        on_failure_target=None,
        max_iterations=4,
        default_target=str(exit_id),
        source_port="out",
        target_port="in",
    )

    serialized = _serialize_edges([loop_edge])

    assert serialized[0]["edge_type"] == "loop"
    assert serialized[0]["max_iterations"] == 4
    assert serialized[0]["default_target"] == str(exit_id)
    nodes = [{"id": str(node_id), "node_type": "agent", "agent_id": str(uuid.uuid4()), "position": {"x": 0, "y": 0}} for node_id in (source_id, target_id, exit_id)]
    assert _validate_graph_update(nodes, serialized) is None


def test_mcp_rejects_loop_edge_with_unknown_default_target() -> None:
    source_id = uuid.uuid4()
    target_id = uuid.uuid4()
    exit_id = uuid.uuid4()
    nodes = [{"id": str(node_id), "node_type": "agent", "agent_id": str(uuid.uuid4()), "position": {"x": 0, "y": 0}} for node_id in (source_id, target_id)]
    edges = [
        {
            "source_node_id": str(source_id),
            "target_node_id": str(target_id),
            "edge_type": "loop",
            "max_iterations": 2,
            "default_target": str(exit_id),
        }
    ]

    error = _validate_graph_update(nodes, edges)

    assert error is not None
    assert error["error"] == "validation_failed"
    assert "default_target" in error["detail"]
    assert str(exit_id) in error["detail"]


def test_mcp_rejects_loop_edge_without_default_target() -> None:
    source_id = uuid.uuid4()
    target_id = uuid.uuid4()
    nodes = [{"id": str(node_id), "node_type": "agent", "agent_id": str(uuid.uuid4()), "position": {"x": 0, "y": 0}} for node_id in (source_id, target_id)]
    edges = [
        {
            "source_node_id": str(source_id),
            "target_node_id": str(target_id),
            "edge_type": "loop",
            "max_iterations": 2,
        }
    ]

    error = _validate_graph_update(nodes, edges)

    assert error is not None
    assert error["error"] == "validation_failed"
    assert "requires default_target" in error["detail"]


def test_mcp_rejects_edge_with_unknown_on_failure_target() -> None:
    source_id = uuid.uuid4()
    target_id = uuid.uuid4()
    ghost_id = uuid.uuid4()
    nodes = [{"id": str(node_id), "node_type": "agent", "agent_id": str(uuid.uuid4()), "position": {"x": 0, "y": 0}} for node_id in (source_id, target_id)]
    edges = [
        {
            "source_node_id": str(source_id),
            "target_node_id": str(target_id),
            "edge_type": "conditional",
            "on_failure_target": str(ghost_id),
        }
    ]

    error = _validate_graph_update(nodes, edges)

    assert error is not None
    assert error["error"] == "validation_failed"
    assert "on_failure_target" in error["detail"]
    assert str(ghost_id) in error["detail"]
