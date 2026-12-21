"""SNAP-03 conformance cases: mint-time model class resolution and fallback recording.

Three shared conformance scenarios run through the real resolution seam and the
real binding snapshot builder:

* served-class success records the declared concrete served identity;
* an unserved class with no declared fallback is refused at mint with the
  named error and records no substitution;
* a declared fallback proceeds only through the declared fallback and records a
  distinct served identity and origin with provenance.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from farna.binding_snapshot import build_slot_snapshots, frozen_model_class_resolutions
from farna.core.model_class_registry import ModelClassNotServedError, resolve_graph_model_classes
from farna.model_class_resolution import (
    DECLARED_FALLBACK_ORIGIN,
    MODEL_CLASS_NOT_SERVED_ERROR_CODE,
    SERVED_CLASS_ORIGIN,
)


@dataclass(frozen=True, slots=True)
class ModelClassConformanceCase:
    """One declared gateway shape and the outcome mint must produce."""

    name: str
    registry_classes: dict[str, dict[str, str]]
    requested_class: str
    expected_served_identity: str | None
    expected_served_origin: str | None
    expected_error_code: str | None


@dataclass(frozen=True, slots=True)
class ModelClassConformanceOutcome:
    """Observed outcome from resolution and snapshot mint for one conformance case."""

    served_identities: tuple[str, ...]
    origins: tuple[str, ...]
    requested_classes: tuple[str, ...]
    served_provenance_class: str
    served_provenance_method: str | None
    node_served_identity: str | None
    node_served_origin: str | None
    class_resolutions: tuple[dict[str, str], ...]
    error_code: str | None
    error_detail: str


CONFORMANCE_CASES: tuple[ModelClassConformanceCase, ...] = (
    ModelClassConformanceCase(
        name="served_class_success",
        registry_classes={"builder": {"model": "gateway/served-builder"}},
        requested_class="builder",
        expected_served_identity="gateway/served-builder",
        expected_served_origin=SERVED_CLASS_ORIGIN,
        expected_error_code=None,
    ),
    ModelClassConformanceCase(
        name="unserved_class_refused",
        registry_classes={"planner": {"model": "gateway/planner"}},
        requested_class="builder",
        expected_served_identity=None,
        expected_served_origin=None,
        expected_error_code=MODEL_CLASS_NOT_SERVED_ERROR_CODE,
    ),
    ModelClassConformanceCase(
        name="declared_fallback_recorded",
        registry_classes={"builder": {"fallback": "gateway/cheap-fallback"}},
        requested_class="builder",
        expected_served_identity="gateway/cheap-fallback",
        expected_served_origin=DECLARED_FALLBACK_ORIGIN,
        expected_error_code=None,
    ),
)


def _sandbox_node(requested_class: str) -> dict[str, Any]:
    return {
        "id": "conformance-node",
        "node_type": "sandbox_agent",
        "template_id": "opencode",
        "model_class": requested_class,
        "agent_commands": ["opencode run --model {{ model }} --auto < /home/user/prompt.md"],
    }


def _write_registry(tmp_path: Path, classes: dict[str, dict[str, str]]) -> str:
    path = tmp_path / "model-management.json"
    path.write_text(json.dumps({"classes": classes}), encoding="utf-8")
    return str(path)


def _refused_outcome(exc: ModelClassNotServedError, node: dict[str, Any]) -> ModelClassConformanceOutcome:
    return ModelClassConformanceOutcome(
        served_identities=(),
        origins=(),
        requested_classes=(),
        served_provenance_class="unavailable",
        served_provenance_method=None,
        node_served_identity=node.get("_model_served_identity"),
        node_served_origin=node.get("_model_served_origin"),
        class_resolutions=(),
        error_code=exc.error_code,
        error_detail=str(exc.detail),
    )


def run_model_class_conformance_case(case: ModelClassConformanceCase, tmp_path: Path) -> ModelClassConformanceOutcome:
    """Run one conformance case through mint resolution and snapshot construction."""
    registry_path = _write_registry(tmp_path, case.registry_classes)
    node = _sandbox_node(case.requested_class)
    try:
        resolve_graph_model_classes([node], pipeline_name="Conformance Pipeline", registry_path=registry_path)
    except ModelClassNotServedError as exc:
        return _refused_outcome(exc, node)
    snapshots = build_slot_snapshots(
        graph_json={"nodes": [node], "edges": []},
        model_backend_pins_json=[],
        model_backend_lookup={},
    )
    model_slot = next(snapshot for snapshot in snapshots if snapshot.slot == "model_endpoint")
    served_provenance = model_slot.model_identity_provenance["model_served_identities"]
    return ModelClassConformanceOutcome(
        served_identities=model_slot.model_served_identities,
        origins=model_slot.model_identity_origins,
        requested_classes=model_slot.model_requested_classes,
        served_provenance_class=served_provenance.provenance_class,
        served_provenance_method=served_provenance.method,
        node_served_identity=node.get("_model_served_identity"),
        node_served_origin=node.get("_model_served_origin"),
        class_resolutions=frozen_model_class_resolutions(model_slot),
        error_code=None,
        error_detail="",
    )


__all__ = [
    "CONFORMANCE_CASES",
    "ModelClassConformanceCase",
    "ModelClassConformanceOutcome",
    "run_model_class_conformance_case",
]
