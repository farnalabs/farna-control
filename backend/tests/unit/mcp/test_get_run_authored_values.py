"""Unit tests for the get_run_authored_values MCP tool (FAR-1397)."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

from sqlalchemy.exc import ProgrammingError

from farna.api.mcp_server import get_run_authored_values
from farna.api.middleware.sensitive_mask import SENSITIVE_VALUE_MASK

_ORG_ID = uuid.UUID("00000000-0000-0000-0000-000000000001")
_RUN_ID = uuid.UUID("00000000-0000-0000-0000-0000000000aa")
_PIPELINE_ID = uuid.UUID("00000000-0000-0000-0000-0000000000bb")
_SNAPSHOT_ID = uuid.UUID("00000000-0000-0000-0000-0000000000cc")
_API_KEY = "mk_testprefix_testsecretkey1234567890abc"


def _make_run(*, owner_team_id: uuid.UUID | None = _ORG_ID) -> SimpleNamespace:
    return SimpleNamespace(
        id=_RUN_ID,
        pipeline_id=_PIPELINE_ID,
        snapshot_id=_SNAPSHOT_ID,
        organisation_id=_ORG_ID,
        owner_team_id=owner_team_id,
    )


def _make_snapshot(*, organisation_id: uuid.UUID = _ORG_ID, parameter_bindings_json: Any = None, graph_json: Any = None) -> SimpleNamespace:
    return SimpleNamespace(
        id=_SNAPSHOT_ID,
        organisation_id=organisation_id,
        snapshot_version=2,
        parameter_bindings_json=parameter_bindings_json,
        graph_json=graph_json if graph_json is not None else {"nodes": [], "edges": []},
    )


def _session_with_snapshot(snapshot: Any) -> tuple[MagicMock, AsyncMock]:
    session = AsyncMock()
    session.get = AsyncMock(return_value=snapshot)
    cm = MagicMock()
    cm.__aenter__ = AsyncMock(return_value=session)
    cm.__aexit__ = AsyncMock(return_value=False)
    return cm, session


class _Context:
    def __enter__(self) -> None:
        from farna.api.mcp_server import _ctx_auth_token, _ctx_auth_type, _ctx_org_id, _ctx_role

        _ctx_org_id.set(_ORG_ID)
        _ctx_role.set("runner")
        _ctx_auth_token.set(_API_KEY)
        _ctx_auth_type.set("api_key")

    def __exit__(self, *_args: object) -> None:
        from farna.api.mcp_server import _ctx_auth_token, _ctx_auth_type, _ctx_org_id, _ctx_role

        _ctx_org_id.set(None)
        _ctx_role.set(None)
        _ctx_auth_token.set(None)
        _ctx_auth_type.set(None)


async def test_returns_run_frozen_authored_values_with_masking() -> None:
    secret = "ghp_" + "0123456789abcdef" * 3
    snapshot = _make_snapshot(
        parameter_bindings_json={
            "node-1": {
                "agent_id": "00000000-0000-0000-0000-0000000000d1",
                "parameter_schema_id": "00000000-0000-0000-0000-0000000000d2",
                "parameter_set_id": "00000000-0000-0000-0000-0000000000d3",
                "resolved_values": {"allowed_files": ["a.py"], "api_key": "opaque", "note": f"token {secret}"},
            }
        }
    )
    cm, _session = _session_with_snapshot(snapshot)
    with (
        _Context(),
        patch("farna.api.mcp_server.validate_current_auth", new=AsyncMock(return_value=True)),
        patch("farna.api.mcp_server.get_run", new=AsyncMock(return_value=_make_run())),
        patch("farna.api.mcp_server._session", return_value=cm),
    ):
        result = await get_run_authored_values(run_id=str(_RUN_ID))

    assert result["run_id"] == str(_RUN_ID)
    assert result["pipeline_id"] == str(_PIPELINE_ID)
    assert result["snapshot_id"] == str(_SNAPSHOT_ID)
    assert result["snapshot_version"] == 2
    assert result["provenance"] == "run_snapshot"
    node = result["nodes"]["node-1"]
    assert node["resolved_values"]["allowed_files"] == ["a.py"]
    assert node["resolved_values"]["api_key"] == SENSITIVE_VALUE_MASK
    assert secret not in node["resolved_values"]["note"]


async def test_legacy_snapshot_falls_back_to_frozen_graph() -> None:
    snapshot = _make_snapshot(
        parameter_bindings_json=None,
        graph_json={"nodes": [{"id": "legacy", "_resolved_parameters": {"allowed_files": ["legacy.py"]}}], "edges": []},
    )
    cm, _session = _session_with_snapshot(snapshot)
    with (
        _Context(),
        patch("farna.api.mcp_server.validate_current_auth", new=AsyncMock(return_value=True)),
        patch("farna.api.mcp_server.get_run", new=AsyncMock(return_value=_make_run())),
        patch("farna.api.mcp_server._session", return_value=cm),
    ):
        result = await get_run_authored_values(run_id=str(_RUN_ID))

    assert result["nodes"]["legacy"]["resolved_values"] == {"allowed_files": ["legacy.py"]}


async def test_missing_run_returns_run_not_found() -> None:
    cm, _session = _session_with_snapshot(_make_snapshot())
    with (
        _Context(),
        patch("farna.api.mcp_server.validate_current_auth", new=AsyncMock(return_value=True)),
        patch("farna.api.mcp_server.get_run", new=AsyncMock(return_value=None)),
        patch("farna.api.mcp_server._session", return_value=cm),
    ):
        result = await get_run_authored_values(run_id=str(_RUN_ID))

    assert result["error"] == "run_not_found"


async def test_missing_or_foreign_snapshot_returns_snapshot_not_found() -> None:
    for snapshot in (None, _make_snapshot(organisation_id=uuid.UUID("00000000-0000-0000-0000-0000000000ff"))):
        cm, _session = _session_with_snapshot(snapshot)
        with (
            _Context(),
            patch("farna.api.mcp_server.validate_current_auth", new=AsyncMock(return_value=True)),
            patch("farna.api.mcp_server.get_run", new=AsyncMock(return_value=_make_run())),
            patch("farna.api.mcp_server._session", return_value=cm),
        ):
            result = await get_run_authored_values(run_id=str(_RUN_ID))
        assert result["error"] == "snapshot_not_found"


async def test_team_scoped_key_cannot_read_another_teams_run() -> None:
    from farna.api.mcp_server import _ctx_team_id

    other_team = uuid.UUID("00000000-0000-0000-0000-0000000000f2")
    cm, _session = _session_with_snapshot(_make_snapshot())
    token = _ctx_team_id.set(uuid.UUID("00000000-0000-0000-0000-0000000000f1"))
    try:
        with (
            _Context(),
            patch("farna.api.mcp_server.validate_current_auth", new=AsyncMock(return_value=True)),
            patch("farna.api.mcp_server.get_run", new=AsyncMock(return_value=_make_run(owner_team_id=other_team))),
            patch("farna.api.mcp_server._session", return_value=cm),
        ):
            result = await get_run_authored_values(run_id=str(_RUN_ID))
    finally:
        _ctx_team_id.reset(token)

    assert result["error"] == "team_boundary_violation"


async def test_revoked_token_returns_auth_error() -> None:
    with patch("farna.api.mcp_server.validate_current_auth", new=AsyncMock(return_value=False)):
        result = await get_run_authored_values(run_id=str(_RUN_ID))

    assert result["error"] == "auth_expired"


async def test_insufficient_scope_returns_authorization_error() -> None:
    from farna.core.mcp.scope_validator import MCPAuthorizationError

    with (
        _Context(),
        patch("farna.api.mcp_server.validate_current_auth", new=AsyncMock(return_value=True)),
        patch("farna.api.mcp_server.check_tool_scope", side_effect=MCPAuthorizationError("no")),
    ):
        result = await get_run_authored_values(run_id=str(_RUN_ID))

    assert result["error"] == "insufficient_scope"


async def test_invalid_uuid_returns_invalid_id() -> None:
    with (
        _Context(),
        patch("farna.api.mcp_server.validate_current_auth", new=AsyncMock(return_value=True)),
    ):
        result = await get_run_authored_values(run_id="not-a-uuid")

    assert result["error"] == "invalid_id"


async def test_wrapper_maps_programming_and_unexpected_errors() -> None:
    cm, _session = _session_with_snapshot(None)
    with (
        _Context(),
        patch("farna.api.mcp_server.validate_current_auth", new=AsyncMock(return_value=True)),
        patch("farna.api.mcp_server.get_run", new=AsyncMock(side_effect=ProgrammingError("s", {}, Exception()))),
        patch("farna.api.mcp_server._session", return_value=cm),
    ):
        programming = await get_run_authored_values(run_id=str(_RUN_ID))

    assert programming["error"] == "migration_required"

    cm, _session = _session_with_snapshot(None)
    with (
        _Context(),
        patch("farna.api.mcp_server.validate_current_auth", new=AsyncMock(return_value=True)),
        patch("farna.api.mcp_server.get_run", new=AsyncMock(side_effect=RuntimeError("boom"))),
        patch("farna.api.mcp_server._session", return_value=cm),
    ):
        unexpected = await get_run_authored_values(run_id=str(_RUN_ID))

    assert unexpected["error"] == "server_error"
