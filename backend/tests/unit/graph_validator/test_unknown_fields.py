"""Unknown-field rejection agrees with the runtime compiler (FAR-3248).

The runtime rejects graph payload fields outside its canonical contract
(``graph_cache._reject_unknown_graph_fields``). The validator used to read only
the fields it knew and ignore the rest, so a graph carrying a mistyped or stale
field passed validation and then failed the first run. These tests hold the two
surfaces together: the ticket's minimal repro is rejected, and the validator's
unknown-field verdict matches the runtime's for every shape exercised.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest

from farna.core.graph_validator import GraphValidator, ValidationResult
from farna.core.pipeline_engine.graph_cache import (
    _reject_unknown_graph_fields,
)
from tests.unit.graph_validator._helpers import codes_of, session_returning, snapshot

# Any code the validator emits for the unknown-field dimension only.
_UNKNOWN_CODES = frozenset(
    {
        "GRAPH_UNKNOWN_TOP_LEVEL_FIELD",
        "GRAPH_UNKNOWN_NODE_FIELD",
        "GRAPH_UNKNOWN_EDGE_FIELD",
    }
)


def _base_graph() -> dict[str, Any]:
    """The minimal graph the ticket uses as the repro, minus the bad field."""
    return {
        "nodes": [{"id": "A"}, {"id": "B"}],
        "edges": [{"source": "A", "target": "B", "type": "normal"}],
    }


async def _validate(graph: dict[str, Any]) -> ValidationResult:
    return await GraphValidator().validate_definition(graph, session_returning([]))


def _check(graph: dict[str, Any]) -> ValidationResult:
    """Run only the new helper, so a test can exercise its shape branches."""
    result = ValidationResult()
    GraphValidator._check_unknown_graph_fields(graph, result)
    return result


def _runtime_rejects(graph: dict[str, Any]) -> bool:
    try:
        _reject_unknown_graph_fields(graph)
    except ValueError:
        return True
    return False


# ---------------------------------------------------------------------------
# The minimal repro from the ticket — fails on the pre-fix validator
# ---------------------------------------------------------------------------


async def test_minimal_repro_unknown_edge_field_is_rejected():
    """The ticket's exact repro must be rejected, not silently accepted."""
    graph = _base_graph()
    graph["edges"][0]["typo_field"] = 1

    result = await _validate(graph)

    assert not result.is_valid
    assert "GRAPH_UNKNOWN_EDGE_FIELD" in codes_of(result)
    issue = next(i for i in result.issues if i.code == "GRAPH_UNKNOWN_EDGE_FIELD")
    assert issue.node_id is None


async def test_repro_message_names_the_offending_edge_field():
    """The message names the bad field, like the runtime's ValueError."""
    graph = _base_graph()
    graph["edges"][0]["typo_field"] = 1

    result = await _validate(graph)
    message = next(i.message for i in result.issues if i.code == "GRAPH_UNKNOWN_EDGE_FIELD")

    assert "typo_field" in message
    assert message.startswith("graph_json edge 0 contains unknown fields: ")


async def test_unknown_node_field_is_rejected_and_named():
    graph = _base_graph()
    graph["nodes"][0]["typo_field"] = True

    result = await _validate(graph)
    message = next(i.message for i in result.issues if i.code == "GRAPH_UNKNOWN_NODE_FIELD")
    issue = next(i for i in result.issues if i.code == "GRAPH_UNKNOWN_NODE_FIELD")

    assert not result.is_valid
    assert "typo_field" in message
    assert "'A'" in message
    assert issue.node_id == "A"


async def test_unknown_top_level_field_is_rejected():
    graph = _base_graph()
    graph["typo_field"] = True

    result = await _validate(graph)
    message = next(i.message for i in result.issues if i.code == "GRAPH_UNKNOWN_TOP_LEVEL_FIELD")

    assert not result.is_valid
    assert "GRAPH_UNKNOWN_TOP_LEVEL_FIELD" in codes_of(result)
    assert message.startswith("graph_json contains unknown fields: ")
    assert "typo_field" in message


# ---------------------------------------------------------------------------
# Engine-internal underscore namespace is exempt, exactly like the runtime
# ---------------------------------------------------------------------------


async def test_underscore_prefixed_node_and_edge_fields_are_allowed():
    """Snapshot/composite internals are stamped before compile; keep them legal."""
    graph = _base_graph()
    graph["nodes"][0]["_resolved_model"] = "opencode-go/deepseek"
    graph["nodes"][0]["_model_origin"] = "registry"
    graph["edges"][0]["_composite_index"] = 0

    result = await _validate(graph)

    assert result.is_valid
    assert not (codes_of(result) & _UNKNOWN_CODES)


def test_mixed_underscore_and_public_unknown_field_reports_only_the_public_one():
    graph = _base_graph()
    graph["nodes"][0]["_resolved_model"] = "m"
    graph["nodes"][0]["typo_field"] = 1

    result = _check(graph)
    messages = [i.message for i in result.issues]

    assert len(result.issues) == 1
    assert "typo_field" in messages[0]
    assert "_resolved_model" not in messages[0]


# ---------------------------------------------------------------------------
# Helper shape branches (non-list entries, non-dict items) must not crash
# and must not invent an unknown-field error
# ---------------------------------------------------------------------------


def test_non_list_entries_are_not_scanned_for_unknown_fields():
    """The helper scans only real lists; a tuple is left to the runtime's list check."""
    result = _check({"nodes": ({"id": "A", "typo_field": 1},), "edges": []})

    assert not result.issues


def test_non_dict_node_entry_is_skipped_without_error():
    result = _check({"nodes": ["not-a-node"], "edges": []})

    assert not result.issues


def test_non_dict_edge_entry_is_skipped_without_error():
    result = _check({"nodes": [], "edges": ["not-an-edge"]})

    assert not result.issues


def test_non_dict_entry_does_not_hide_a_later_unknown_field():
    result = _check({"nodes": ["not-a-node", {"id": "B", "typo_field": 1}], "edges": []})

    codes = codes_of(result)
    assert "GRAPH_UNKNOWN_NODE_FIELD" in codes


def test_clean_entry_does_not_hide_a_later_unknown_field():
    result = _check({"nodes": [{"id": "A"}, {"id": "B", "typo_field": 1}], "edges": []})

    codes = codes_of(result)
    assert "GRAPH_UNKNOWN_NODE_FIELD" in codes


def test_non_list_nodes_entry_does_not_hide_an_unknown_edge_field():
    result = _check({"nodes": ("not-a-list",), "edges": [{"source": "A", "target": "B", "typo": 1}]})

    codes = codes_of(result)
    assert "GRAPH_UNKNOWN_EDGE_FIELD" in codes


def test_edge_without_id_names_the_index():
    graph = {"nodes": [], "edges": [{"source": "A", "target": "B", "typo": 1}]}

    result = _check(graph)
    message = next(i.message for i in result.issues if i.code == "GRAPH_UNKNOWN_EDGE_FIELD")

    assert "0" in message
    assert "typo" in message


def test_clean_graph_emits_no_issue():
    result = _check(_base_graph())

    assert not result.issues


# ---------------------------------------------------------------------------
# Agreement: the validator's unknown-field verdict matches the runtime's
# ---------------------------------------------------------------------------


def test_validator_and_runtime_share_the_same_field_sets():
    """The validator reuses the compiler's sets, not a copy, so they cannot drift."""
    from farna.core.graph_validator import _types as shared
    from farna.core.pipeline_engine import graph_cache as runtime

    assert runtime._GRAPH_TOP_LEVEL_FIELDS is shared._GRAPH_TOP_LEVEL_FIELDS
    assert runtime._GRAPH_NODE_FIELDS is shared._GRAPH_NODE_FIELDS
    assert runtime._GRAPH_EDGE_FIELDS is shared._GRAPH_EDGE_FIELDS


def _add_unknown_edge_field(graph: dict[str, Any]) -> None:
    graph["edges"][0]["typo_field"] = 1


def _add_unknown_node_field(graph: dict[str, Any]) -> None:
    graph["nodes"][0]["typo_field"] = 1


def _add_unknown_top_level_field(graph: dict[str, Any]) -> None:
    graph["typo_field"] = 1


def _add_underscore_node_field(graph: dict[str, Any]) -> None:
    graph["nodes"][0]["_resolved_parameters"] = {"x": 1}


def _add_underscore_edge_field(graph: dict[str, Any]) -> None:
    graph["edges"][0]["_composite_index"] = 0


@pytest.mark.parametrize(
    "mutate",
    [
        pytest.param(lambda g: None, id="clean"),
        pytest.param(_add_unknown_edge_field, id="unknown-edge-field"),
        pytest.param(_add_unknown_node_field, id="unknown-node-field"),
        pytest.param(_add_unknown_top_level_field, id="unknown-top-level-field"),
        pytest.param(_add_underscore_node_field, id="underscore-node-field"),
        pytest.param(_add_underscore_edge_field, id="underscore-edge-field"),
    ],
)
async def test_validator_and_runtime_agree_on_the_unknown_field_verdict(mutate):
    graph = _base_graph()
    mutate(graph)

    result = await _validate(graph)
    validator_rejects = bool(codes_of(result) & _UNKNOWN_CODES)

    assert validator_rejects == _runtime_rejects(graph)


async def test_graph_the_validator_accepts_is_accepted_by_the_runtime():
    """The one-directional property: validator accepts => the runtime compiles."""
    graph = _base_graph()

    result = await _validate(graph)

    assert result.is_valid
    assert not _runtime_rejects(graph)


# ---------------------------------------------------------------------------
# The run-time surface (validate_for_run) enforces it too
# ---------------------------------------------------------------------------


async def test_validate_for_run_rejects_the_minimal_repro():
    graph = _base_graph()
    graph["edges"][0]["typo_field"] = 1
    snap = snapshot(graph, created_at=datetime.now(UTC))

    result = await GraphValidator().validate_for_run(snap, {}, session_returning([]))

    assert "GRAPH_UNKNOWN_EDGE_FIELD" in codes_of(result)
