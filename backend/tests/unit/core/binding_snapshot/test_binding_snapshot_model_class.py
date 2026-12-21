"""SNAP-03 snapshot proofs: served identity, origin/provenance and fail-closed mint refusal."""

from __future__ import annotations

import uuid
from typing import Any

import pytest

from farna.binding_snapshot import (
    BindingSnapshotValidationError,
    ModelClassNotServedMintError,
    build_slot_snapshots,
)
from farna.model_class_resolution import (
    DECLARED_FALLBACK_ORIGIN,
    MODEL_CLASS_NOT_SERVED_ERROR_CODE,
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


def test_snapshot_mint_refuses_requested_class_without_served_identity() -> None:
    backend_id = str(uuid.uuid4())
    node = _node()
    node.pop("_model_served_identity")
    node.pop("_model_served_origin")
    lookup = {backend_id: {"provider": "openai", "model_id": "planner-model", "fallback_backend_ids": None}}
    with pytest.raises(ModelClassNotServedMintError) as excinfo:
        build_slot_snapshots(
            graph_json={"nodes": [{**node, "model_backend_id": backend_id}], "edges": []},
            model_backend_pins_json=[],
            model_backend_lookup=lookup,
        )
    error = excinfo.value
    assert error.code == MODEL_CLASS_NOT_SERVED_ERROR_CODE
    assert error.error_code == MODEL_CLASS_NOT_SERVED_ERROR_CODE
    assert error.requested_class == "builder"
    assert error.endpoint == "model_endpoint/openai"
    assert error.node_id == "node-1"
    assert "builder" in str(error)
    assert "model_endpoint/openai" in str(error)


def test_snapshot_mint_refusal_names_unbound_model_endpoint_when_no_backend_is_bound() -> None:
    node = _node()
    node.pop("_model_served_identity")
    node.pop("_model_served_origin")
    with pytest.raises(ModelClassNotServedMintError) as excinfo:
        build_slot_snapshots(graph_json={"nodes": [node], "edges": []})
    assert excinfo.value.endpoint == "unbound:model_endpoint"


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
