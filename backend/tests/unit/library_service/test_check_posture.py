"""FAR-2940 / FAR-2971: the check posture of shipped library entries.

The catalogue positions checks as gates. FAR-2971 made an ``check`` a pinnable
library primitive and install/upgrade materialise a pinned check as a real
``checks`` row bound to the installed pipeline, so the platform CAN now attach a
quality check to an entry. No shipped entry pins one yet, so every job-shaped
entry still states plainly that it carries no quality check (a real HITL gate is
separate and left intact). This module pins both halves:

* the label is present on every currently-shipped entry and on no non-entry
  primitive;
* the new capability is real (``check`` is a primitive type and an allowed pin
  type), while the remaining limits are explicit (no seeded entry pins one, the
  composite engine still refuses ``model_judge``, install still strips declared
  ``policy_gate`` blocks).
"""

from __future__ import annotations

from typing import Any

import pytest

from farna.core.composite_engine.composite_binding import CheckDefinitionConfig, OutputValidation
from farna.core.composite_engine.expander import run_output_validation
from farna.core.library_service import _BUILTIN_PRIMITIVES
from farna.core.library_service._seed_data import NO_QUALITY_CHECK_TAG
from farna.core.library_service.primitive_types import (
    COLLECTION_PIN_TYPES,
    ENTRY_PRIMITIVE_TYPES,
    NON_ENTRY_PRIMITIVE_TYPES,
    PRIMITIVE_TYPES,
)

# The only check types the composite engine can run — both validate output
# SHAPE, never quality (see composite_engine/expander.py).
_SHAPE_ONLY_CHECK_TYPES = frozenset({"regex", "json_schema"})


def _entries() -> list[Any]:
    return [prim for prim in _BUILTIN_PRIMITIVES if prim.primitive_type in ENTRY_PRIMITIVE_TYPES]


def _non_entries() -> list[Any]:
    return [prim for prim in _BUILTIN_PRIMITIVES if prim.primitive_type in NON_ENTRY_PRIMITIVE_TYPES]


# ---------------------------------------------------------------------------
# The classification is exhaustive, so a new primitive type cannot slip past
# the label unclassified.
# ---------------------------------------------------------------------------


def test_entry_and_non_entry_types_partition_every_primitive_type() -> None:
    assert not (ENTRY_PRIMITIVE_TYPES & NON_ENTRY_PRIMITIVE_TYPES)
    union = ENTRY_PRIMITIVE_TYPES | NON_ENTRY_PRIMITIVE_TYPES
    assert union.issuperset(PRIMITIVE_TYPES)
    assert union.issubset(PRIMITIVE_TYPES)


def test_seeded_entries_and_non_entries_exist() -> None:
    assert len(_entries()) > 20
    assert _non_entries()


# ---------------------------------------------------------------------------
# The visible label.
# ---------------------------------------------------------------------------


def test_every_shipped_entry_carries_the_no_quality_check_label() -> None:
    missing = [prim.slug for prim in _entries() if NO_QUALITY_CHECK_TAG not in prim.tags]
    assert not missing, f"entries without the {NO_QUALITY_CHECK_TAG!r} label: {missing}"


def test_the_label_leads_the_tag_list_so_the_card_renders_it() -> None:
    """``LibraryPrimitiveCard`` renders only the first three tags."""
    not_first = [prim.slug for prim in _entries() if not prim.tags or prim.tags[0] != NO_QUALITY_CHECK_TAG]
    assert not not_first, f"entries whose label is not the first tag: {not_first}"


def test_no_shipped_entry_carries_the_label_twice() -> None:
    doubled = [prim.slug for prim in _entries() if prim.tags.count(NO_QUALITY_CHECK_TAG) > 1]
    assert not doubled, f"entries with a duplicated label: {doubled}"


def test_no_non_entry_primitive_carries_the_entry_label() -> None:
    stray = [prim.slug for prim in _non_entries() if NO_QUALITY_CHECK_TAG in prim.tags]
    assert not stray, f"non-entry primitives wrongly labelled as entries: {stray}"


def _has_real_hitl_gate(prim: Any) -> bool:
    """A real, engine-enforced human gate: a manual node or a human_only edge."""
    content = prim.content_json or {}
    for nodes_key in ("nodes", "graph_nodes"):
        nodes = content.get(nodes_key) or []
        if any(isinstance(node, dict) and node.get("node_type") == "manual" for node in nodes):
            return True
    for edges_key in ("edges", "graph_edges"):
        edges = content.get(edges_key) or []
        if any(isinstance(edge, dict) and (edge.get("hitl_review_config") or {}).get("human_only") for edge in edges):
            return True
    return False


def test_a_gate_tag_only_claims_a_real_hitl_gate() -> None:
    """A ``gate`` tag is allowed only where a real HITL gate exists.

    A manual/``human_only`` HITL gate is engine-enforced and legitimate, so an
    entry that carries one may call itself a gate. What is not allowed is a
    bare ``gate`` tag claiming a QUALITY gate the platform cannot attach.
    """
    claiming = [prim.slug for prim in _entries() if "gate" in prim.tags and not _has_real_hitl_gate(prim)]
    assert not claiming, f"entries claiming a gate with no real HITL gate: {claiming}"


def test_the_label_is_exposed_on_the_library_api_response() -> None:
    """The seeded label must survive serialisation on the real API response model."""
    from farna.api.routes.library import LibraryPrimitiveResponse

    entries = _entries()
    assert entries
    for prim in entries:
        response = LibraryPrimitiveResponse.model_validate(prim)
        assert NO_QUALITY_CHECK_TAG in response.tags, f"{prim.slug} lost the label on the API response"


# ---------------------------------------------------------------------------
# The platform CAN now attach a quality check to an entry (FAR-2971); the
# remaining limits are explicit.
# ---------------------------------------------------------------------------


def test_check_primitive_type_exists() -> None:
    assert "check" in PRIMITIVE_TYPES


def test_collection_pins_can_name_an_check() -> None:
    assert "check" in COLLECTION_PIN_TYPES


def test_check_is_not_an_entry() -> None:
    """An check is the check an entry pins, never a unit of work itself."""
    assert "check" in NON_ENTRY_PRIMITIVE_TYPES
    assert "check" not in ENTRY_PRIMITIVE_TYPES


def test_no_shipped_composite_runs_a_non_shape_check() -> None:
    offenders: list[tuple[str, Any]] = []
    for prim in _BUILTIN_PRIMITIVES:
        if prim.primitive_type != "composite":
            continue
        content = prim.content_json or {}
        definitions = (content.get("output_validation") or {}).get("check_definitions") or []
        for definition in definitions:
            if definition.get("type") not in _SHAPE_ONLY_CHECK_TYPES:
                offenders.append((prim.slug, definition.get("type")))
    assert not offenders, f"composites claiming a non-shape check: {offenders}"


def test_composite_engine_refuses_model_judge() -> None:
    """The one in-library check carrier cannot run a quality check (ADR 066 D11)."""
    validation = OutputValidation(check_definitions=[CheckDefinitionConfig(id="quality-1", name="quality", type="model_judge")])
    with pytest.raises(NotImplementedError):
        run_output_validation({"result": "x"}, validation)


def test_no_shipped_entry_declares_a_policy_gate() -> None:
    """Install strips declared ``policy_gate`` blocks, so a declared one is inert."""
    offenders: list[str] = []
    for prim in _entries():
        content = prim.content_json or {}
        for node_key in ("nodes", "graph_nodes"):
            if any(isinstance(node, dict) and node.get("policy_gate") for node in content.get(node_key) or []):
                offenders.append(prim.slug)
                break
    assert not offenders, f"entries declaring a gate that install strips: {offenders}"


def test_no_shipped_agent_carries_an_inert_check_list() -> None:
    """``Agent.checks`` round-trips through install but has no runtime consumer."""
    offenders: list[str] = []
    for prim in _entries():
        if prim.primitive_type != "agent":
            continue
        if (prim.content_json or {}).get("checks"):
            offenders.append(prim.slug)
    assert not offenders, f"agents carrying an inert checks list: {offenders}"
