"""SNAP-03 unit proofs: gateway served-class declaration, named refusal and baked metadata."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, cast

import pytest

from farna.core.model_class_registry import (
    MODEL_ORIGIN_NODE_MODEL_CLASS,
    ModelClassNotServedError,
    ModelClassResolutionError,
    gateway_declaration_from_registry,
    resolve_graph_model_classes,
)
from farna.model_class_resolution import (
    DECLARED_FALLBACK_ORIGIN,
    MODEL_CLASS_NOT_SERVED_ERROR_CODE,
    MODEL_REQUESTED_CLASS_METADATA_KEY,
    MODEL_SERVED_IDENTITY_METADATA_KEY,
    MODEL_SERVED_ORIGIN_METADATA_KEY,
    SERVED_CLASS_ORIGIN,
    GatewayModelClassNotServedError,
    ModelClassGatewayDeclaration,
    resolve_model_class,
)


def _settlement_declaration(*, served: Any = None, fallbacks: Any = None) -> ModelClassGatewayDeclaration:
    return ModelClassGatewayDeclaration(
        identifier="gateway-one",
        served_classes={"builder": "gateway/served-builder"} if served is None else served,
        declared_fallbacks={"builder": "gateway/fallback-builder"} if fallbacks is None else fallbacks,
    )


def _sandbox_node(model_class: str) -> dict[str, Any]:
    return {
        "id": "n1",
        "node_type": "sandbox_agent",
        "template_id": "opencode",
        "model_class": model_class,
        "agent_commands": ["opencode run --model {{ model }} --auto < /home/user/prompt.md"],
    }


def _write_registry(tmp_path: Path, payload: dict[str, Any]) -> str:
    path = tmp_path / "model-management.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    return str(path)


def test_gateway_declaration_normalises_maps_and_lists_declared_classes() -> None:
    declaration = ModelClassGatewayDeclaration(
        identifier="  gateway-one  ",
        served_classes={" builder ": " gateway/served "},
        declared_fallbacks={" runner": " gateway/fallback "},
    )
    assert declaration.identifier == "gateway-one"
    assert declaration.served_classes == {"builder": "gateway/served"}
    assert declaration.declared_fallbacks == {"runner": "gateway/fallback"}
    assert declaration.declared_classes == ("builder", "runner")


@pytest.mark.parametrize(
    ("identifier", "served", "fallbacks"),
    [
        ("   ", {}, {}),
        ("gateway", cast(Any, ["not-a-mapping"]), {}),
        ("gateway", {"builder": "model"}, cast(Any, ["not-a-mapping"])),
        ("gateway", {"   ": "model"}, {}),
        ("gateway", {"builder": "   "}, {}),
    ],
    ids=["blank-identifier", "served-not-mapping", "fallbacks-not-mapping", "blank-class", "blank-identity"],
)
def test_gateway_declaration_rejects_malformed_inputs(identifier: str, served: Any, fallbacks: Any) -> None:
    with pytest.raises(ValueError, match="Model class gateway declaration"):
        ModelClassGatewayDeclaration(identifier=identifier, served_classes=served, declared_fallbacks=fallbacks)


def test_resolve_model_class_served_class_success() -> None:
    declaration = _settlement_declaration(served={"builder": "gateway/served-builder"}, fallbacks={})
    resolution = resolve_model_class(declaration, "  builder ")
    assert resolution.requested_class == "builder"
    assert resolution.served_identity == "gateway/served-builder"
    assert resolution.origin == SERVED_CLASS_ORIGIN
    assert resolution.gateway_identifier == "gateway-one"


def test_resolve_model_class_served_class_wins_over_declared_fallback() -> None:
    declaration = _settlement_declaration()
    resolution = resolve_model_class(declaration, "builder", endpoint="model_endpoint/custom")
    assert resolution.served_identity == "gateway/served-builder"
    assert resolution.origin == SERVED_CLASS_ORIGIN


def test_resolve_model_class_declared_fallback_proceeds_only_through_fallback() -> None:
    declaration = _settlement_declaration(served={"planner": "gateway/planner"}, fallbacks={"builder": "gateway/cheap-builder"})
    resolution = resolve_model_class(declaration, "builder")
    assert resolution.served_identity == "gateway/cheap-builder"
    assert resolution.origin == DECLARED_FALLBACK_ORIGIN
    assert resolution.served_identity != "gateway/planner"


def test_resolve_model_class_unserved_class_fails_closed_with_named_error() -> None:
    declaration = _settlement_declaration(served={"planner": "gateway/planner"}, fallbacks={"reviewer": "gateway/reviewer"})
    with pytest.raises(GatewayModelClassNotServedError) as excinfo:
        resolve_model_class(declaration, "builder", endpoint="model_endpoint/custom")
    error = excinfo.value
    assert error.error_code == MODEL_CLASS_NOT_SERVED_ERROR_CODE
    assert error.requested_class == "builder"
    assert error.endpoint == "model_endpoint/custom"
    assert "model endpoint gateway 'model_endpoint/custom'" in str(error)
    assert "builder" in str(error)
    assert "model_endpoint.model_class_not_served" in str(error)


@pytest.mark.parametrize("requested_class", ["   ", 7], ids=["blank", "non-string"])
def test_resolve_model_class_blank_or_non_string_class_is_rejected(requested_class: Any) -> None:
    declaration = _settlement_declaration()
    with pytest.raises(ValueError, match="requested model class"):
        resolve_model_class(declaration, cast(Any, requested_class))


def test_resolve_model_class_unserved_error_without_known_classes() -> None:
    declaration = ModelClassGatewayDeclaration(identifier="empty-gateway", served_classes={})
    with pytest.raises(GatewayModelClassNotServedError) as excinfo:
        resolve_model_class(declaration, "builder")
    assert "declared classes" not in str(excinfo.value)
    assert excinfo.value.endpoint == "empty-gateway"


def test_gateway_declaration_from_registry_skips_malformed_and_reads_model_and_fallback() -> None:
    registry = {
        "classes": {
            "builder": {"model": "gateway/served-builder", "fallback": "gateway/declared-fallback"},
            "soft": {"fallback": "gateway/soft-fallback"},
            "hollow": {"purpose": "no model or fallback"},
            "malformed": "not-an-object",
            "   ": {"model": "gateway/ignored"},
            cast(Any, 7): {"model": "gateway/ignored-int-key"},
        }
    }
    declaration = gateway_declaration_from_registry(registry, identifier="registry-gateway")
    assert declaration.identifier == "registry-gateway"
    assert declaration.served_classes == {"builder": "gateway/served-builder"}
    assert declaration.declared_fallbacks == {
        "builder": "gateway/declared-fallback",
        "soft": "gateway/soft-fallback",
    }


def test_resolve_graph_model_classes_bakes_served_identity_and_origin_for_served_class(tmp_path: Path) -> None:
    registry_path = _write_registry(
        tmp_path,
        {"classes": {"builder": {"model": "gateway/served-builder", "fallback": "gateway/unused-fallback"}}},
    )
    node = _sandbox_node("builder")
    resolve_graph_model_classes([node], pipeline_name="Any Pipeline", registry_path=registry_path)
    assert node["_resolved_model"] == "gateway/served-builder"
    assert node["_model_origin"] == MODEL_ORIGIN_NODE_MODEL_CLASS
    assert node[MODEL_REQUESTED_CLASS_METADATA_KEY] == "builder"
    assert node[MODEL_SERVED_IDENTITY_METADATA_KEY] == "gateway/served-builder"
    assert node[MODEL_SERVED_ORIGIN_METADATA_KEY] == SERVED_CLASS_ORIGIN


def test_resolve_graph_model_classes_bakes_distinct_fallback_identity_and_origin(tmp_path: Path) -> None:
    registry_path = _write_registry(tmp_path, {"classes": {"builder": {"fallback": "gateway/cheap-fallback"}}})
    node = _sandbox_node("builder")
    resolve_graph_model_classes([node], pipeline_name="Any Pipeline", registry_path=registry_path)
    assert node["_resolved_model"] == "gateway/cheap-fallback"
    assert node["_model_origin"] == MODEL_ORIGIN_NODE_MODEL_CLASS
    assert node[MODEL_REQUESTED_CLASS_METADATA_KEY] == "builder"
    assert node[MODEL_SERVED_IDENTITY_METADATA_KEY] == "gateway/cheap-fallback"
    assert node[MODEL_SERVED_ORIGIN_METADATA_KEY] == DECLARED_FALLBACK_ORIGIN
    assert node[MODEL_SERVED_IDENTITY_METADATA_KEY] != node["model_class"]


def test_resolve_graph_model_classes_unserved_class_raises_named_error_without_substitution(tmp_path: Path) -> None:
    registry_path = _write_registry(tmp_path, {"classes": {"planner": {"model": "gateway/planner"}}})
    node = _sandbox_node("builder")
    with pytest.raises(ModelClassNotServedError) as excinfo:
        resolve_graph_model_classes([node], pipeline_name="Any Pipeline", registry_path=registry_path)
    error = excinfo.value
    assert error.error_code == MODEL_CLASS_NOT_SERVED_ERROR_CODE
    assert "builder" in str(error.detail)
    assert "n1" in str(error.detail)
    assert "model endpoint gateway" in str(error.detail)
    assert isinstance(error, ModelClassResolutionError)
    assert MODEL_SERVED_IDENTITY_METADATA_KEY not in node
    assert MODEL_SERVED_ORIGIN_METADATA_KEY not in node


def test_canonical_not_served_error_is_caught_by_every_handler_base(tmp_path: Path) -> None:
    """There is ONE canonical API-facing ModelClassNotServedError.

    It subclasses ModelClassResolutionError (and HTTPException) so a handler
    importing either base catches the refusal that mint actually raises; the
    neutral gateway leaf is a separate, explicitly named class.
    """
    from fastapi import HTTPException as FastAPIHTTPException

    from farna.core.model_class_registry import ModelClassNotServedError
    from farna.model_class_resolution import GatewayModelClassNotServedError as LeafNotServedError

    assert ModelClassNotServedError is not LeafNotServedError
    assert not issubclass(LeafNotServedError, ModelClassResolutionError)
    registry_path = _write_registry(tmp_path, {"classes": {"planner": {"model": "gateway/planner"}}})
    node = _sandbox_node("builder")
    with pytest.raises(ModelClassResolutionError) as excinfo:
        resolve_graph_model_classes([node], pipeline_name="Any Pipeline", registry_path=registry_path)
    error = excinfo.value
    assert isinstance(error, ModelClassNotServedError)
    assert isinstance(error, FastAPIHTTPException)
    assert error.error_code == MODEL_CLASS_NOT_SERVED_ERROR_CODE
