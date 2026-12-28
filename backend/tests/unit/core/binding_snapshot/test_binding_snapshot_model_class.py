"""SNAP-03 snapshot proofs: served identity, origin/provenance and fail-closed mint refusal."""

from __future__ import annotations

from typing import Any

import pytest

from farna.binding_snapshot import (
    BindingSnapshotValidationError,
    build_slot_snapshots,
)
from farna.model_class_resolution import (
    DECLARED_FALLBACK_ORIGIN,
    SERVED_CLASS_ORIGIN,
)


def _model_slot(snapshots: tuple[Any, ...]) -> Any:
    return next(snapshot for snapshot in snapshots if snapshot.slot == "model_endpoint")


def _node(**overrides: Any) -> dict[str, Any]:
    node: dict[str, Any] = {
        "id": "node-1",
        "node_type": "sandbox_agent",
        "model_class": "builder",
        "_model_origin": "node_model_class",
        "_resolved_model": "gateway/served-builder",
        "_model_requested_class": "builder",
        "_model_served_identity": "gateway/served-builder",
        "_model_served_origin": SERVED_CLASS_ORIGIN,
    }
    node.update(overrides)
    return node


def test_snapshot_records_served_identity_with_derived_provenance() -> None:
    snapshots = build_slot_snapshots(graph_json={"nodes": [_node()], "edges": []})
    model_slot = _model_slot(snapshots)
    assert model_slot.model_requested_classes == ("builder",)
    assert model_slot.model_served_identities == ("gateway/served-builder",)
    assert model_slot.model_identity_origins == (SERVED_CLASS_ORIGIN, "node_model_class")
    provenance = model_slot.model_identity_provenance["model_served_identities"]
    assert provenance.provenance_class == "derived"
    assert provenance.method == "run_snapshot.node_model_served_identity_resolution"


def test_snapshot_records_served_identity_without_requested_class() -> None:
    node = _node()
    node.pop("model_class")
    node.pop("_model_requested_class")
    model_slot = _model_slot(build_slot_snapshots(graph_json={"nodes": [node], "edges": []}))
    assert model_slot.model_served_identities == ("gateway/served-builder",)
    assert not model_slot.model_requested_classes


def test_snapshot_records_baked_requested_class_without_declared_node_class() -> None:
    node = _node()
    node.pop("model_class")
    model_slot = _model_slot(build_slot_snapshots(graph_json={"nodes": [node], "edges": []}))
    assert model_slot.model_requested_classes == ("builder",)
    assert model_slot.model_served_identities == ("gateway/served-builder",)


def test_snapshot_records_declared_fallback_as_distinct_served_identity_and_origin() -> None:
    fallback_node = _node(
        _resolved_model="gateway/cheap-fallback",
        _model_served_identity="gateway/cheap-fallback",
        _model_served_origin=DECLARED_FALLBACK_ORIGIN,
    )
    served_slot = _model_slot(build_slot_snapshots(graph_json={"nodes": [_node()], "edges": []}))
    fallback_slot = _model_slot(build_slot_snapshots(graph_json={"nodes": [fallback_node], "edges": []}))
    assert fallback_slot.model_served_identities == ("gateway/cheap-fallback",)
    assert fallback_slot.model_served_identities != served_slot.model_served_identities
    assert DECLARED_FALLBACK_ORIGIN in fallback_slot.model_identity_origins
    assert DECLARED_FALLBACK_ORIGIN not in served_slot.model_identity_origins
    provenance = fallback_slot.model_identity_provenance["model_served_identities"]
    assert provenance.provenance_class == "derived"
    assert provenance.method == "run_snapshot.node_model_served_identity_resolution"


def test_snapshot_without_resolved_served_identity_records_unavailable_with_reason() -> None:
    node = _node()
    node.pop("_model_served_identity")
    node.pop("_model_served_origin")
    model_slot = _model_slot(build_slot_snapshots(graph_json={"nodes": [node], "edges": []}))
    assert model_slot.model_requested_classes == ("builder",)
    assert not model_slot.model_served_identities
    provenance = model_slot.model_identity_provenance["model_served_identities"]
    assert provenance.provenance_class == "unavailable"
    assert provenance.reason == "no model class was resolved to a served identity at mint"
    assert DECLARED_FALLBACK_ORIGIN not in model_slot.model_identity_origins


def test_class_only_served_run_records_requested_identity_unavailable_with_honest_reason() -> None:
    model_slot = _model_slot(build_slot_snapshots(graph_json={"nodes": [_node()], "edges": []}))
    assert model_slot.model_requested_classes == ("builder",)
    assert not model_slot.model_requested_identities
    provenance = model_slot.model_identity_provenance["model_requested_identities"]
    assert provenance.provenance_class == "unavailable"
    assert provenance.reason == "no model identity is pinned or requested for this run"
    assert model_slot.model_served_identities == ("gateway/served-builder",)


def test_snapshot_records_each_nodes_served_identity_and_origin_aggregates() -> None:
    served_node = _node()
    fallback_node = _node(
        id="node-2",
        model_class="reviewer",
        _model_requested_class="reviewer",
        _model_origin="registry_pipeline_map",
        _resolved_model="gateway/cheap-reviewer",
        _model_served_identity="gateway/cheap-reviewer",
        _model_served_origin=DECLARED_FALLBACK_ORIGIN,
    )
    model_slot = _model_slot(build_slot_snapshots(graph_json={"nodes": [served_node, fallback_node], "edges": []}))
    assert model_slot.model_requested_classes == ("builder", "reviewer")
    assert model_slot.model_served_identities == ("gateway/cheap-reviewer", "gateway/served-builder")
    assert model_slot.model_identity_origins == (
        "declared_fallback",
        "gateway_served_class",
        "node_model_class",
        "registry_pipeline_map",
    )
    provenance = model_slot.model_identity_provenance["model_served_identities"]
    assert provenance.provenance_class == "derived"
    assert provenance.method == "run_snapshot.node_model_served_identity_resolution"


def test_model_slot_binding_config_does_not_carry_unwired_per_node_resolution_records() -> None:
    model_slot = _model_slot(build_slot_snapshots(graph_json={"nodes": [_node()], "edges": []}))
    assert "model_class_resolutions" not in model_slot.binding_config
    execution_slot = next(snapshot for snapshot in build_slot_snapshots() if snapshot.slot == "execution_environment")
    assert "model_class_resolutions" not in execution_slot.binding_config


def test_legacy_node_preserves_baked_resolved_identity_and_origin() -> None:
    node = {
        "id": "legacy-node",
        "node_type": "sandbox_agent",
        "model_class": "builder",
        "_model_origin": "node_model_class",
        "_resolved_model": "gateway/legacy-builder",
    }
    model_slot = _model_slot(build_slot_snapshots(graph_json={"nodes": [node], "edges": []}))
    assert model_slot.model_requested_classes == ("builder",)
    assert model_slot.model_requested_identities == ("gateway/legacy-builder",)
    assert model_slot.model_identity_origins == ("node_model_class",)
    assert model_slot.model_identity_provenance["model_requested_identities"].provenance_class == "derived"
    assert model_slot.model_identity_provenance["model_identity_origins"].provenance_class == "derived"
    assert not model_slot.model_served_identities
    assert model_slot.model_identity_provenance["model_served_identities"].provenance_class == "unavailable"


def test_legacy_node_without_origin_records_graph_resolved_origin() -> None:
    node = {
        "id": "legacy-node",
        "node_type": "sandbox_agent",
        "model_class": "builder",
        "_resolved_model": "gateway/legacy-builder",
    }
    model_slot = _model_slot(build_slot_snapshots(graph_json={"nodes": [node], "edges": []}))
    assert model_slot.model_requested_identities == ("gateway/legacy-builder",)
    assert model_slot.model_identity_origins == ("graph_resolved_model",)


def test_snapshot_rejects_served_identity_without_valid_served_origin() -> None:
    node = _node(_model_served_origin="invented-origin")
    with pytest.raises(BindingSnapshotValidationError) as excinfo:
        build_slot_snapshots(graph_json={"nodes": [node], "edges": []})
    detail = str(excinfo.value)
    assert "node-1" in detail
    assert "gateway_served_class" in detail
    assert "declared_fallback" in detail


def test_snapshot_rejects_blank_served_origin() -> None:
    node = _node(_model_served_origin="   ")
    with pytest.raises(BindingSnapshotValidationError):
        build_slot_snapshots(graph_json={"nodes": [node], "edges": []})
