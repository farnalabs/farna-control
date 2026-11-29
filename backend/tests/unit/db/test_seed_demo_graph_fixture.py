"""The frontend layout test lays out a copy of the seeded demo graphs (FAR-2859)."""

import json
from pathlib import Path

from farna.db import seed_demo

_FIXTURE = Path(__file__).resolve().parents[4] / "frontend" / "src" / "__tests__" / "fixtures" / "demo-seed-graphs.json"


def test_frontend_graph_fixture_matches_the_seeded_pipelines() -> None:
    seeded = {
        spec.name: {
            "nodes": [{"id": seed_demo.demo_node_id(spec.name, node.key), "label": node.label, "node_type": node.node_type} for node in spec.nodes],
            "edges": [
                {
                    "source": seed_demo.demo_node_id(spec.name, edge.source),
                    "target": seed_demo.demo_node_id(spec.name, edge.target),
                    "edge_type": edge.edge_type,
                }
                for edge in spec.edges
            ],
        }
        for spec in seed_demo._DEMO_PIPELINES
    }

    assert json.loads(_FIXTURE.read_text(encoding="utf-8")) == seeded
