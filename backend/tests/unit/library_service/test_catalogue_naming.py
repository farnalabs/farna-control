"""FAR-2941: catalogue naming, prerequisites and count pins.

The shipped catalogue is the public set of built-in library entries. This
module pins the three things the naming pass settled:

* the real counts (sixteen collections among eighty-two built-in primitives,
  and Simplest Workflow is a workflow, not a collection);
* every collection states its own prerequisites in ``content_json`` so a card
  can show the cost of the entry before a user installs it;
* no internal recipe number or ticket identifier reaches the buyer-visible
  name or description, and the two category-creating entries name their
  closest comparison and say plainly that they are not that shape.
"""

from __future__ import annotations

import re
from typing import Any

from farna.core.library_service import _BUILTIN_PRIMITIVES
from farna.core.library_service._seed_data import _BUILTIN_BY_ID, _BUILTIN_BY_SLUG

_COLLECTION_TYPE = "library_collection"
_EXPECTED_COLLECTIONS = 16
_EXPECTED_PRIMITIVES = 82

# Buyer-visible copy lives in these four places: the row name/description and
# the copies the collection's content carries for the card/detail/API readers.
_INTERNAL_NUMBER = re.compile(r"\bEntry \d+\b")
_TICKET_ID = re.compile(r"\bFAR-\d+\b")


def _collections() -> list[Any]:
    return [prim for prim in _BUILTIN_PRIMITIVES if prim.primitive_type == _COLLECTION_TYPE]


def _public_copy(prim: Any) -> list[str]:
    content = prim.content_json or {}
    values = [prim.name, prim.description]
    for key in ("name", "description"):
        value = content.get(key)
        if isinstance(value, str):
            values.append(value)
    return [value for value in values if isinstance(value, str)]


def test_the_shipped_catalogue_counts() -> None:
    assert len(_BUILTIN_PRIMITIVES) == _EXPECTED_PRIMITIVES
    assert len(_collections()) == _EXPECTED_COLLECTIONS


def test_builtin_catalogue_ids_are_unique_and_indexed() -> None:
    ids = [str(prim.id) for prim in _BUILTIN_PRIMITIVES]
    assert len(ids) == len(set(ids)), "duplicate builtin primitive ids overwrite _BUILTIN_BY_ID"
    assert len(_BUILTIN_BY_ID) == len(_BUILTIN_PRIMITIVES)
    assert len(_BUILTIN_PRIMITIVES) == _EXPECTED_PRIMITIVES
    assert len(_BUILTIN_BY_SLUG) == len(_BUILTIN_PRIMITIVES)
    assert str(_BUILTIN_BY_SLUG[("agent", "harness-agent-starter")].id) == "00000000-0000-0000-0000-0000000000b1"
    assert str(_BUILTIN_BY_ID[_BUILTIN_BY_SLUG[("agent", "harness-agent-starter")].id].id) == "00000000-0000-0000-0000-0000000000b1"
    assert _BUILTIN_BY_SLUG[("agent", "harness-agent-starter")].slug != "prompt-to-pr-pipeline"
    stack_ids = {
        "python-implementer": "00000000-0000-0000-0000-0000000000b5",
        "python-reviewer": "00000000-0000-0000-0000-0000000000b6",
        "python-fixer": "00000000-0000-0000-0000-0000000000b7",
        "vue-typescript-implementer": "00000000-0000-0000-0000-0000000000b8",
        "vue-typescript-reviewer": "00000000-0000-0000-0000-0000000000b9",
        "vue-typescript-fixer": "00000000-0000-0000-0000-0000000000ba",
    }
    for slug, expected_id in stack_ids.items():
        assert str(_BUILTIN_BY_SLUG[("agent", slug)].id) == expected_id
    reviewer_starter_ids = {
        ("pipeline_template", "reviewer-starter-review-pipeline"): "00000000-0000-0000-0000-000000000100",
        ("library_collection", "reviewer-starter"): "00000000-0000-0000-0000-000000000101",
    }
    for key, expected_id in reviewer_starter_ids.items():
        assert str(_BUILTIN_BY_SLUG[key].id) == expected_id
    generic_role_ids = {
        "implementer": "00000000-0000-0000-0000-0000000000bb",
        "reviewer": "00000000-0000-0000-0000-0000000000bc",
        "fixer": "00000000-0000-0000-0000-0000000000bd",
    }
    for slug, expected_id in generic_role_ids.items():
        assert str(_BUILTIN_BY_SLUG[("agent", slug)].id) == expected_id
    starter_factory_ids = {
        ("pipeline_template", "starter-issue-to-pr-pipeline"): "00000000-0000-0000-0000-000000000130",
        ("pipeline_template", "starter-pr-review-pipeline"): "00000000-0000-0000-0000-000000000131",
        ("pipeline_template", "starter-fix-ci-pipeline"): "00000000-0000-0000-0000-000000000132",
        ("library_collection", "starter-factory"): "00000000-0000-0000-0000-000000000133",
    }
    for key, expected_id in starter_factory_ids.items():
        assert str(_BUILTIN_BY_SLUG[key].id) == expected_id


def test_simplest_workflow_is_a_workflow_not_a_collection() -> None:
    workflow = _BUILTIN_BY_SLUG[("workflow", "simplest-workflow")]
    assert workflow.primitive_type == "workflow"
    assert not any(prim.slug == "simplest-workflow" for prim in _collections())


def test_every_collection_declares_its_prerequisites() -> None:
    missing = [prim.slug for prim in _collections() if not (prim.content_json or {}).get("prerequisites")]
    assert not missing, f"collections with no prerequisites: {missing}"


def test_every_prerequisite_has_a_kind_and_a_label() -> None:
    malformed: list[tuple[str, Any]] = []
    for prim in _collections():
        for item in (prim.content_json or {}).get("prerequisites") or []:
            if not isinstance(item, dict):
                malformed.append((prim.slug, item))
                continue
            if not isinstance(item.get("kind"), str) or not item["kind"]:
                malformed.append((prim.slug, item))
                continue
            if not isinstance(item.get("label"), str) or not item["label"].strip():
                malformed.append((prim.slug, item))
    assert not malformed, f"malformed prerequisite entries: {malformed}"


def test_collection_names_are_unique() -> None:
    names = [prim.name for prim in _collections()]
    assert len(names) == len(set(names))


def test_no_internal_recipe_number_or_ticket_reaches_public_copy() -> None:
    offenders: list[tuple[str, str]] = []
    for prim in _collections():
        for value in _public_copy(prim):
            if _INTERNAL_NUMBER.search(value) or _TICKET_ID.search(value):
                offenders.append((prim.slug, value))
    assert not offenders, f"internal labels in public copy: {offenders}"


def test_category_creating_entries_state_what_they_are_not() -> None:
    for slug in ("improve-codebase", "bug-hunter"):
        prim = _BUILTIN_BY_SLUG[(_COLLECTION_TYPE, slug)]
        description = prim.description or ""
        assert "Closest comparison" in description, f"{slug} lost its closest-comparison sentence"
        assert "This is not that" in description, f"{slug} lost its not-that statement"


def test_the_api_response_carries_the_prerequisites() -> None:
    from farna.api.routes.library import LibraryPrimitiveResponse

    for prim in _collections():
        response = LibraryPrimitiveResponse.model_validate(prim)
        prerequisites = response.content_json.get("prerequisites")
        assert prerequisites, f"{prim.slug} lost its prerequisites on the API response"
