"""Behavioural unit tests for the run-start facade's graph and input validation.

The run-admission use case moved out of the route module into
``farna.api.services.run_application``, so the branches it carries are now
changed lines that the changed-lines coverage gate measures. The route-level
tests drive it over HTTP and cover the paths the API can actually reach, but a
few defensive branches are unreachable through the wire shape (the request model
types the payload as an object, and an entry node is normally agent-backed).
These direct tests pin those branches so the moved logic keeps the coverage it
had inside the route module.
"""

from __future__ import annotations

import uuid
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import HTTPException

from farna.api.services import run_application


def test_entry_candidates_accept_the_legacy_target_key_and_skip_targetless_edges() -> None:
    """An edge may name its target as ``target`` (legacy) or omit it entirely."""
    graph: dict[str, Any] = {
        "nodes": [{"id": "a"}, {"id": "b"}, {"id": "c"}],
        "edges": [
            {"target_node_id": "b"},
            {"target": "c"},
            {"source_node_id": "c"},
        ],
    }
    entry_candidates = run_application._find_entry_candidates(graph)
    assert [node["id"] for node in entry_candidates] == ["a"]


async def test_require_valid_entry_agent_returns_when_the_node_has_no_agent_id() -> None:
    """A node with no agent id is not validated - and issues no query."""
    session = MagicMock()
    session.execute = AsyncMock()
    await run_application._require_valid_entry_agent(session, {"id": "start"})
    session.execute.assert_not_awaited()


async def test_validate_run_input_basics_accepts_an_object_payload() -> None:
    """A valid object payload passes the checks and still resolves the entry agent."""
    result = MagicMock()
    result.scalar_one_or_none.return_value = MagicMock()
    session = MagicMock()
    session.execute = AsyncMock(return_value=result)
    graph: dict[str, Any] = {
        "nodes": [{"id": "start", "agent_id": str(uuid.uuid4())}],
        "edges": [],
    }
    await run_application._validate_run_input_basics(session, graph, {"prompt": "hello"})
    session.execute.assert_awaited_once()


async def test_validate_run_input_basics_rejects_a_payload_that_is_not_an_object() -> None:
    """A non-object payload is a 422 even though the wire model forbids it today."""
    result = MagicMock()
    result.scalar_one_or_none.return_value = MagicMock()
    session = MagicMock()
    session.execute = AsyncMock(return_value=result)
    graph: dict[str, Any] = {
        "nodes": [{"id": "start", "agent_id": str(uuid.uuid4())}],
        "edges": [],
    }
    with pytest.raises(HTTPException) as raised:
        await run_application._validate_run_input_basics(session, graph, cast(Any, ["not", "an", "object"]))
    assert raised.value.status_code == 422
