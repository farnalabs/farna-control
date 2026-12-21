"""SNAP-03 snapshot proofs: served identity, origin/provenance and fail-closed mint refusal."""

from __future__ import annotations

from dataclasses import replace
from typing import Any

import pytest

from farna.binding_snapshot import (
    BindingSnapshotValidationError,
    build_slot_snapshots,
    frozen_model_class_resolutions,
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
    assert frozen_model_class_resolutions(model_slot) == (
        {
            "node_id": "node-1",
            "requested_class": "builder",
            "served_identity": "gateway/served-builder",
            "origin": SERVED_CLASS_ORIGIN,
        },
    )


def test_snapshot_records_served_identity_without_requested_class_without_pairing() -> None:
    node = _node()
    node.pop("model_class")
    node.pop("_model_requested_class")
    model_slot = _model_slot(build_slot_snapshots(graph_json={"nodes": [node], "edges": []}))
    assert model_slot.model_served_identities == ("gateway/served-builder",)
    assert not frozen_model_class_resolutions(model_slot)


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
    assert frozen_model_class_resolutions(fallback_slot) == (
        {
            "node_id": "node-1",
            "requested_class": "builder",
            "served_identity": "gateway/cheap-fallback",
            "origin": DECLARED_FALLBACK_ORIGIN,
        },
    )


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


def test_snapshot_pairs_served_identity_with_its_origin_per_node() -> None:
    served_node = _node()
    fallback_node = _node(
        id="node-2",
        model_class="reviewer",
        _model_requested_class="reviewer",
        _resolved_model="gateway/cheap-reviewer",
        _model_served_identity="gateway/cheap-reviewer",
        _model_served_origin=DECLARED_FALLBACK_ORIGIN,
    )
    model_slot = _model_slot(build_slot_snapshots(graph_json={"nodes": [served_node, fallback_node], "edges": []}))
    resolutions = {entry["node_id"]: entry for entry in frozen_model_class_resolutions(model_slot)}
    assert resolutions == {
        "node-1": {
            "node_id": "node-1",
            "requested_class": "builder",
            "served_identity": "gateway/served-builder",
            "origin": SERVED_CLASS_ORIGIN,
        },
        "node-2": {
            "node_id": "node-2",
            "requested_class": "reviewer",
            "served_identity": "gateway/cheap-reviewer",
            "origin": DECLARED_FALLBACK_ORIGIN,
        },
    }


def test_frozen_model_class_resolutions_tolerates_missing_malformed_and_non_model_slots() -> None:
    model_slot = _model_slot(build_slot_snapshots(graph_json={"nodes": [_node()], "edges": []}))
    execution_slot = next(snapshot for snapshot in build_slot_snapshots() if snapshot.slot == "execution_environment")
    assert not frozen_model_class_resolutions(None)
    assert not frozen_model_class_resolutions(execution_slot)
    malformed = next(snapshot for snapshot in build_slot_snapshots() if snapshot.slot == "model_endpoint")
    assert not frozen_model_class_resolutions(malformed)
    non_list = replace(model_slot, binding_config={"model_class_resolutions": "not-a-list"})
    assert not frozen_model_class_resolutions(non_list)
    mixed = replace(
        model_slot,
        binding_config={
            "model_class_resolutions": [
                "not-a-mapping",
                {"node_id": None},
                {"node_id": "n", "requested_class": None},
                {"node_id": "n", "requested_class": "builder"},
                {"node_id": "n", "requested_class": "builder", "served_identity": "m"},
                {"node_id": "n", "requested_class": "builder", "served_identity": "m", "origin": "   "},
                {"node_id": "n", "requested_class": "builder", "served_identity": "m", "origin": "x"},
                {"node_id": " n ", "requested_class": " builder ", "served_identity": " m ", "origin": " gateway_served_class "},
            ]
        },
    )
    assert frozen_model_class_resolutions(mixed) == (
        {
            "node_id": "n",
            "requested_class": "builder",
            "served_identity": "m",
            "origin": "x",
        },
        {
            "node_id": "n",
            "requested_class": "builder",
            "served_identity": "m",
            "origin": "gateway_served_class",
        },
    )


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
