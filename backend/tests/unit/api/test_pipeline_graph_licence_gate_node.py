"""FAR-2935 — the API graph model round-trips the licence_gate node.

The deterministic gate node must be authorable/editable/exportable through the
same public graph write model as every other node type, including its two
run-input key config fields. The graph built here is the seeded pipeline shape
(node ids regenerated to UUIDs exactly as install does).
"""

from __future__ import annotations

import uuid

import pytest
from pydantic import ValidationError

from farna.api.routes.pipelines import PipelineGraphNode, PipelineGraphUpdate
from farna.core.licence_gate import content


def _seeded_node_payloads() -> tuple[list[dict[str, object]], list[dict[str, object]]]:
    node_ids = {str(node["id"]): uuid.uuid4() for node in content.PIPELINE["graph_nodes"]}
    nodes: list[dict[str, object]] = []
    for raw in content.PIPELINE["graph_nodes"]:
        payload = {key: value for key, value in raw.items() if key not in {"agent_index", "input_schema_json"}}
        payload["id"] = node_ids[str(raw["id"])]
        if payload.get("node_type") == "agent":
            payload["agent_id"] = uuid.uuid4()
        nodes.append(payload)
    edges = [
        {
            "id": uuid.uuid4(),
            "source_node_id": node_ids[str(edge["source_node_id"])],
            "target_node_id": node_ids[str(edge["target_node_id"])],
            "edge_type": edge["edge_type"],
        }
        for edge in content.PIPELINE["edges"]
    ]
    return nodes, edges


class TestLicenceGateQueryNodeModel:
    def test_a_licence_gate_node_round_trips_with_its_config_keys(self) -> None:
        raw = next(node for node in content.PIPELINE["graph_nodes"] if node.get("node_type") == "licence_gate")
        payload = dict(raw)
        payload["id"] = uuid.uuid4()

        parsed = PipelineGraphNode.model_validate(payload)
        round_tripped = PipelineGraphNode.model_validate(parsed.model_dump(mode="json"))

        assert round_tripped.node_type == "licence_gate"
        assert round_tripped.manifest_input_key == content.MANIFEST_INPUT_KEY
        assert round_tripped.licence_inventory_input_key == content.INVENTORY_INPUT_KEY

    def test_the_seeded_installed_graph_round_trips_through_the_graph_model(self) -> None:
        nodes, edges = _seeded_node_payloads()

        graph = PipelineGraphUpdate.model_validate({"nodes": nodes, "edges": edges})
        round_tripped = PipelineGraphUpdate.model_validate(graph.model_dump(mode="json"))

        node_types = {node.node_type for node in round_tripped.nodes}
        assert node_types == {"licence_gate", "agent"}
        gate = next(node for node in round_tripped.nodes if node.node_type == "licence_gate")
        assert gate.manifest_input_key == content.MANIFEST_INPUT_KEY
        assert round_tripped.edges[0].source_node_id == gate.id

    def test_a_licence_gate_node_may_not_carry_an_agent(self) -> None:
        payload = {
            "id": uuid.uuid4(),
            "node_type": "licence_gate",
            "position": {"x": 0, "y": 0},
            "agent_id": uuid.uuid4(),
        }

        with pytest.raises(ValidationError, match="cannot reference an agent"):
            PipelineGraphNode.model_validate(payload)

    def test_a_licence_gate_node_may_not_carry_a_connector_binding(self) -> None:
        payload = {
            "id": uuid.uuid4(),
            "node_type": "licence_gate",
            "position": {"x": 0, "y": 0},
            "connector_binding": {"type": "github", "instance_id": str(uuid.uuid4())},
        }

        with pytest.raises(ValidationError, match="cannot have connector bindings"):
            PipelineGraphNode.model_validate(payload)
