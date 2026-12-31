"""Permission-key effective-role tests for Farna Agents and snippet permissions."""

from __future__ import annotations

import pytest

from farna.auth.permissions import PermissionDenied, assert_org_role, resolve_required
from farna.core.mcp.scope_validator import TOOL_SCOPE_REQUIREMENTS


@pytest.mark.parametrize(
    ("permission", "required"),
    [
        ("agent.publish", "operator"),
        ("agent.export", "operator"),
        ("snippet.manage", "operator"),
        ("snippet.list", "viewer"),
    ],
)
def test_new_agent_and_snippet_permission_effective_roles(permission: str, required: str) -> None:
    assert resolve_required(permission) == required
    assert assert_org_role(required, required, permission) is None
    lower_roles = [role for role in ("viewer", "runner", "operator", "admin") if role != required]
    if required == "viewer":
        lower_roles = []
    if required == "operator":
        lower_roles = ["viewer", "runner"]
    for role in lower_roles:
        with pytest.raises(PermissionDenied):
            assert_org_role(role, required, permission)


def test_agent_snippet_mcp_tool_permission_keys_are_declared() -> None:
    expected = {
        "list_agent_versions": "agent.list",
        "get_agent_version": "agent.list",
        "preview_agent_version": "agent.list",
        "export_agent_version": "agent.export",
        "create_agent_version": "agent.update",
        "update_agent_version": "agent.update",
        "publish_agent_version": "agent.publish",
        "archive_agent_version": "agent.publish",
        "list_snippets": "snippet.list",
        "get_snippet": "snippet.list",
        "list_snippet_versions": "snippet.list",
        "get_snippet_version": "snippet.list",
        "list_snippet_folders": "snippet.list",
        "list_tags": "snippet.list",
        "create_snippet": "snippet.manage",
        "update_snippet": "snippet.manage",
        "delete_snippet": "snippet.manage",
        "create_snippet_version": "snippet.manage",
        "set_snippet_tags": "snippet.manage",
        "create_snippet_folder": "snippet.manage",
        "update_snippet_folder": "snippet.manage",
        "delete_snippet_folder": "snippet.manage",
        "create_tag": "snippet.manage",
        "delete_tag": "snippet.manage",
    }
    for tool, permission in expected.items():
        assert TOOL_SCOPE_REQUIREMENTS[tool] == permission
        assert resolve_required(permission) in {"viewer", "operator"}


def test_export_tool_requires_operator_role() -> None:
    from farna.core.mcp.scope_validator import resolve_tool_access

    allowed_runner, key_runner = resolve_tool_access(
        tool="export_agent_version",
        action=None,
        role="runner",
        key_scope="user",
        auth_type="jwt",
        allowed_tools=None,
        kill_switch=True,
    )
    assert allowed_runner is False
    assert key_runner == "agent.export"
    allowed_viewer, key_viewer = resolve_tool_access(
        tool="export_agent_version",
        action=None,
        role="viewer",
        key_scope="user",
        auth_type="jwt",
        allowed_tools=None,
        kill_switch=True,
    )
    assert allowed_viewer is False
    assert key_viewer == "agent.export"
    allowed_operator, key_operator = resolve_tool_access(
        tool="export_agent_version",
        action=None,
        role="operator",
        key_scope="user",
        auth_type="jwt",
        allowed_tools=None,
        kill_switch=True,
    )
    assert allowed_operator is True
    assert key_operator == "agent.export"


def test_rest_denial_request_resource_helpers() -> None:
    import uuid
    from types import SimpleNamespace

    from farna.api.dependencies import _record_rest_permission_denial, _request_denial_resource_id
    from farna.auth.jwt import TenantPrincipal

    assert _request_denial_resource_id(None) is None
    bad_request = SimpleNamespace(path_params={"agent_id": "not-a-uuid", "snippet_id": None})
    assert _request_denial_resource_id(bad_request) is None
    good_id = uuid.uuid4()
    request = SimpleNamespace(
        path_params={"agent_id": "not-a-uuid", "version_id": str(good_id)},
        method="GET",
        url=SimpleNamespace(path="/api/v1/agents/x/versions/y"),
    )
    assert _request_denial_resource_id(request) == good_id
    principal = TenantPrincipal(
        username="orgless",
        organisation_id=None,
        account_id=uuid.uuid4(),
        org_role="viewer",
    )
    import asyncio

    asyncio.run(
        _record_rest_permission_denial(
            object(),
            principal,
            permission="agent.list",
            required="viewer",
            detail="denied",
            request=request,
        )
    )


def test_mcp_error_and_resource_helpers() -> None:
    import uuid

    from fastapi import HTTPException

    from farna.api.mcp_tools._farna_agents import _tool_resource_id, agent_mcp_error

    mapped_client = agent_mcp_error(HTTPException(status_code=422, detail={"field": "x"}))
    assert mapped_client == {"error": "validation_failed", "detail": "{'field': 'x'}"}
    mapped_server = agent_mcp_error(HTTPException(status_code=503, detail="down"))
    assert mapped_server == {"error": "server_error", "detail": "down"}
    assert agent_mcp_error(RuntimeError("other")) is None

    def sample(agent_id, snippet_id=None):
        return agent_id, snippet_id

    agent_uuid = uuid.uuid4()
    assert _tool_resource_id(sample, (agent_uuid,), {}) == agent_uuid
    assert _tool_resource_id(sample, (), {"snippet_id": "not-a-uuid"}) is None
    snippet_uuid = uuid.uuid4()
    assert _tool_resource_id(sample, (), {"snippet_id": str(snippet_uuid)}) == snippet_uuid
    assert _tool_resource_id(object(), (), {}) is None
