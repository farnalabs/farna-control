"""FAR-2940: no shipped library entry can pin or run a quality eval.

The catalogue positions evals as gates, but no shipped primitive can carry a
quality eval today, so every job-shaped entry states plainly that it is a
check and not a gate. This module pins both halves:

* the label is present on every shipped entry and on no non-entry primitive;
* the platform cannot attach a real quality eval to an entry (collection pins
  exclude ``eval``, no eval primitive type exists, install strips declared
  ``policy_gate`` blocks, and the composite engine refuses ``model_judge``).
"""

from __future__ import annotations

from typing import Any

import pytest

from farna.core.composite_engine.composite_binding import EvalDefinitionConfig, OutputValidation
from farna.core.composite_engine.expander import run_output_validation
from farna.core.library_service import _BUILTIN_PRIMITIVES
from farna.core.library_service._seed_data import (
    CHECK_NOT_GATE_TAG,
    ENTRY_PRIMITIVE_TYPES,
    NON_ENTRY_PRIMITIVE_TYPES,
)
from farna.core.library_service.primitive_types import COLLECTION_PIN_TYPES, PRIMITIVE_TYPES

# The only eval types the composite engine can run — both validate output
# SHAPE, never quality (see composite_engine/expander.py).
_SHAPE_ONLY_EVAL_TYPES = frozenset({"regex", "json_schema"})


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


def test_every_shipped_entry_carries_the_check_not_gate_label() -> None:
    missing = [prim.slug for prim in _entries() if CHECK_NOT_GATE_TAG not in prim.tags]
    assert not missing, f"entries without the {CHECK_NOT_GATE_TAG!r} label: {missing}"


def test_the_label_leads_the_tag_list_so_the_card_renders_it() -> None:
    """``LibraryPrimitiveCard`` renders only the first three tags."""
    not_first = [prim.slug for prim in _entries() if not prim.tags or prim.tags[0] != CHECK_NOT_GATE_TAG]
    assert not not_first, f"entries whose label is not the first tag: {not_first}"


def test_no_shipped_entry_carries_the_label_twice() -> None:
    doubled = [prim.slug for prim in _entries() if prim.tags.count(CHECK_NOT_GATE_TAG) > 1]
    assert not doubled, f"entries with a duplicated label: {doubled}"


def test_no_non_entry_primitive_carries_the_entry_label() -> None:
    stray = [prim.slug for prim in _non_entries() if CHECK_NOT_GATE_TAG in prim.tags]
    assert not stray, f"non-entry primitives wrongly labelled as entries: {stray}"


def test_no_entry_claims_a_bare_gate_tag() -> None:
    """A bare ``gate`` tag claims a gate; only output-shape checks exist today.

    HITL human gates are a real, engine-enforced gate and are named in prose,
    never as this tag. A bare ``gate`` tag on an entry would claim a quality
    gate the platform cannot attach.
    """
    claiming = [prim.slug for prim in _entries() if "gate" in prim.tags]
    assert not claiming, f"entries claiming a gate their only check cannot enforce: {claiming}"


def test_the_label_is_exposed_on_the_library_api_response() -> None:
    from farna.api.routes.library import LibraryPrimitiveResponse

    assert "tags" in LibraryPrimitiveResponse.model_fields


# ---------------------------------------------------------------------------
# The platform cannot attach a quality eval to an entry.
# ---------------------------------------------------------------------------


def test_no_eval_primitive_type_exists() -> None:
    assert "eval" not in PRIMITIVE_TYPES


def test_collection_pins_cannot_name_an_eval() -> None:
    allowed = frozenset({"schema", "agent", "workflow", "pipeline_template"})
    assert COLLECTION_PIN_TYPES.issuperset(allowed)
    assert COLLECTION_PIN_TYPES.issubset(allowed)


def test_no_shipped_composite_runs_a_non_shape_eval() -> None:
    offenders: list[tuple[str, Any]] = []
    for prim in _BUILTIN_PRIMITIVES:
        if prim.primitive_type != "composite":
            continue
        content = prim.content_json or {}
        definitions = (content.get("output_validation") or {}).get("eval_definitions") or []
        for definition in definitions:
            if definition.get("type") not in _SHAPE_ONLY_EVAL_TYPES:
                offenders.append((prim.slug, definition.get("type")))
    assert not offenders, f"composites claiming a non-shape eval: {offenders}"


def test_composite_engine_refuses_model_judge() -> None:
    """The one in-library eval carrier cannot run a quality eval (ADR 066 D11)."""
    validation = OutputValidation(eval_definitions=[EvalDefinitionConfig(id="quality-1", name="quality", type="model_judge")])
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


def test_no_shipped_agent_carries_an_inert_eval_list() -> None:
    """``Agent.evals`` round-trips through install but has no runtime consumer."""
    offenders: list[str] = []
    for prim in _entries():
        if prim.primitive_type != "agent":
            continue
        if (prim.content_json or {}).get("evals"):
            offenders.append(prim.slug)
    assert not offenders, f"agents carrying an inert evals list: {offenders}"
