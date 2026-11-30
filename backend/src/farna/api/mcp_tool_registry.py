"""MCP tool registry — single source of truth for tool definitions.

Generates OpenAI-compatible tool definitions from the MCP server tool registry,
eliminating the hand-maintained mirror in assistant.py.

Usage:
    from farna.api.mcp_tool_registry import build_tool_registry, get_mcp_tool_definitions
    await build_tool_registry()
    tools = get_mcp_tool_definitions()
"""

from typing import Any

_tool_definitions: list[dict[str, Any]] | None = None
_registry_built = False


async def build_tool_registry() -> None:  # NOSONAR S7503 - async API seam for callers
    """Build the MCP tool registry from the server's registered tools."""
    global _tool_definitions, _registry_built
    if _registry_built:
        return

    from farna.api.mcp_server import mcp

    # Read the public SDK listing surface (``MCPServer.list_tools()``) rather
    # than the private ``_tool_manager._tools`` mapping. The public ``Tool``
    # entries carry the same name/description/input schema metadata.
    tool_defs: list[dict[str, Any]] = []
    for tool in await mcp.list_tools():
        params = tool.input_schema or {"type": "object", "properties": {}}
        if not isinstance(params, dict):
            params = {"type": "object", "properties": {}}
        tool_def = {
            "type": "function",
            "function": {
                "name": tool.name,
                "description": tool.description or "",
                "parameters": params,
            },
        }
        tool_defs.append(tool_def)

    _tool_definitions = tool_defs
    _registry_built = True


def get_mcp_tool_definitions() -> list[dict[str, Any]]:
    """Return cached OpenAI-compatible MCP tool definitions."""
    return list(_tool_definitions or [])
