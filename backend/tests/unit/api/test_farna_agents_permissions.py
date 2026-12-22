"""Permission-key effective-role tests for Farna Agents and snippet permissions."""

from __future__ import annotations

import pytest

from farna.auth.permissions import PermissionDenied, assert_org_role, resolve_required
from farna.core.mcp.scope_validator import TOOL_SCOPE_REQUIREMENTS


@pytest.mark.parametrize(
    ("permission", "required"),
    [
        ("agent.publish", "operator"),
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
        "export_agent_version": "agent.list",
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
