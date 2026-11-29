"""Seeded agent connector_type_refs must use the object form, never bare strings."""

from __future__ import annotations

from typing import Any

from farna.core.library_service import _BUILTIN_PRIMITIVES


def _seeded_agent_entries() -> list[tuple[str, dict[str, Any]]]:
    entries: list[tuple[str, dict[str, Any]]] = []
    for prim in _BUILTIN_PRIMITIVES:
        content = prim.content_json or {}
        if prim.primitive_type == "agent":
            entries.append((prim.slug, content))
        for nested in content.get("agents", []) if prim.primitive_type == "pipeline_template" else []:
            entries.append((f"{prim.slug}/{nested.get('name')}", nested))
    return entries


def test_seeded_agents_were_found() -> None:
    assert len(_seeded_agent_entries()) > 5


def test_no_seeded_agent_has_bare_string_connector_ref() -> None:
    bare = [(label, ref) for label, entry in _seeded_agent_entries() for ref in entry.get("connector_type_refs", []) if not isinstance(ref, dict)]
    assert not bare, f"bare-string connector_type_refs: {bare}"


def test_seeded_agent_refs_have_type_and_capabilities() -> None:
    bad = [(label, ref) for label, entry in _seeded_agent_entries() for ref in entry.get("connector_type_refs", []) if not (isinstance(ref.get("connector_type"), str) and isinstance(ref.get("capabilities"), list))]
    assert not bad, f"malformed refs: {bad}"


# ---------------------------------------------------------------------------
# FAR-2887: the shipped pipeline templates must survive materialisation intact
# ---------------------------------------------------------------------------


def _seeded_pipeline_templates() -> list[Any]:
    return [prim for prim in _BUILTIN_PRIMITIVES if prim.primitive_type == "pipeline_template"]


def test_seeded_pipeline_templates_were_found() -> None:
    assert len(_seeded_pipeline_templates()) >= 3


def test_seeded_pipeline_templates_keep_hitl_edges_and_manual_schemas() -> None:
    """The seeded HITL gate and manual output schema survive the bundle build.

    Template materialisation used to copy only a node's id/type/label/position
    and an edge's endpoints, silently dropping the seeded HITL gate config and
    the manual node's output schema (FAR-2887). Assert the REAL shipped templates
    keep both through the shared bundle builder.
    """
    from farna.core.library_service.install import _build_bundle_from_pins

    for prim in _seeded_pipeline_templates():
        content = prim.content_json or {}
        source_edges = content.get("edges") or []
        bundle = _build_bundle_from_pins([prim])

        if any(edge.get("hitl_review_config") for edge in source_edges):
            assert any(edge.get("hitl_review_config") for edge in bundle["edges"]), f"{prim.slug} lost its HITL gate config"

        source_manual = [node for node in content.get("graph_nodes") or [] if node.get("node_type") == "manual"]
        if source_manual:
            bundle_manual = [node for node in bundle["pipeline"]["graph_nodes_json"] if node.get("node_type") == "manual"]
            assert len(bundle_manual) == len(source_manual), f"{prim.slug} lost a manual gate node"
            for source_node, bundle_node in zip(source_manual, bundle_manual, strict=True):
                if source_node.get("output_schema_json"):
                    assert bundle_node.get("output_schema_json") == source_node["output_schema_json"], f"{prim.slug} lost a manual output schema"
