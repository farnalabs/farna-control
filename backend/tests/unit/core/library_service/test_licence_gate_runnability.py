"""FAR-2935 — the licence_gate node is classified as model-free.

Readiness must follow the engine's node factory: the deterministic gate calls
no model, so a graph/install containing it must not gain a model-backend
requirement from this node.
"""

from __future__ import annotations

from farna.core.library_service.runnability import NO_MODEL_NODE_TYPES, _node_uses_model


def test_licence_gate_is_in_the_no_model_node_types() -> None:
    assert "licence_gate" in NO_MODEL_NODE_TYPES


def test_a_licence_gate_node_does_not_use_a_model() -> None:
    assert _node_uses_model({"id": "gate", "node_type": "licence_gate"}) is False


def test_a_plain_agent_node_still_uses_a_model() -> None:
    assert _node_uses_model({"id": "agent", "node_type": "agent"}) is True
