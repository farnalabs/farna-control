"""The shared connector-team gate helper (FAR-1515 MAJOR 4).

Pins every arm of the shared enforcement helper directly, so the single copy
that library-import and from-template paths now delegate to keeps all three
outcomes: no-op, unresolvable-binding 409, and cross-team-mismatch 409.
"""

from __future__ import annotations

import uuid
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from farna.api.routes import _connector_team_gate as gate
from farna.core.team_visibility import ConnectorBindingMissingError


async def test_empty_bindings_is_a_noop(monkeypatch: pytest.MonkeyPatch) -> None:
    finder = AsyncMock()
    monkeypatch.setattr(gate, "find_connector_team_mismatches", finder)

    await gate.enforce_connector_team_gate(AsyncMock(), org_id=uuid.uuid4(), owner_team_id=None, bindings=[])

    finder.assert_not_awaited()


async def test_team_mismatch_raises_named_conflict(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(gate, "find_connector_team_mismatches", AsyncMock(return_value=[object()]))
    monkeypatch.setattr(gate, "connector_team_mismatch_detail", lambda _mismatches: "connector_team_mismatch: bad")

    with pytest.raises(HTTPException) as exc_info:
        await gate.enforce_connector_team_gate(AsyncMock(), org_id=uuid.uuid4(), owner_team_id=None, bindings=[{"connector_id": "x"}])

    assert exc_info.value.status_code == 409
    assert exc_info.value.detail == "connector_team_mismatch: bad"


async def test_unresolvable_binding_raises_named_conflict(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        gate,
        "find_connector_team_mismatches",
        AsyncMock(side_effect=ConnectorBindingMissingError([("connector-1", "node-1")])),
    )

    with pytest.raises(HTTPException) as exc_info:
        await gate.enforce_connector_team_gate(AsyncMock(), org_id=uuid.uuid4(), owner_team_id=None, bindings=[{"connector_id": "x"}])

    assert exc_info.value.status_code == 409
    assert "connector_team_mismatch" in exc_info.value.detail
