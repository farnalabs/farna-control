"""Farna Agents version MCP tools: drafts, publish, archive, preview and export."""

from __future__ import annotations

import uuid
from typing import Any

from farna.api.mcp_audit import mcp_audited
from farna.api.mcp_server import (
    _RETRY_DB,
    _ctx_key_grants,
    mcp,
)
from farna.api.mcp_tools._farna_agents import agent_mcp_tool
from farna.api.mcp_tools._patch_surface import (
    _ctx_org_id_val,
    _ctx_role_val,
    _ctx_user_id_val,
    _parse_uuid_param,
    _session,
)
from farna.auth.permissions import SECRET_USE_PERMISSION, PermissionDenied, effective_permission_denied
from farna.core.agent_version_service import (
    archive_agent_version_service,
    create_draft_version_service,
    export_agent_version_service,
    mask_resolution_json,
    mask_version_artifacts,
    preview_agent_version_service,
    publish_agent_version_service,
    update_draft_version_service,
)
from farna.db.crud.agent_errors import AgentNotFoundError
from farna.db.crud.agent_version import (
    AgentVersionChildren,
    children_for_version,
    children_for_versions,
    get_agent,
)
from farna.db.crud.agent_version import (
    get_agent_version as db_get_agent_version,
)
from farna.db.crud.agent_version import (
    list_agent_versions as db_list_agent_versions,
)
from farna.db.models.agent_version import AGENT_VERSION_STATUSES, AgentVersion


def _secret_use_denial() -> PermissionDenied | None:
    """The accurate denial when the caller lacks effective ``secret.use``, else ``None``."""
    return effective_permission_denied(
        _ctx_role_val(),
        _ctx_key_grants.get(None),
        SECRET_USE_PERMISSION,
        kill_switch_eligible=False,
    )


def _agent_version_iso(value: Any) -> str | None:
    return value.isoformat() if value is not None else None


def _agent_version_dict(version: AgentVersion, children: AgentVersionChildren) -> dict[str, Any]:
    resolved, secret_rows = mask_version_artifacts(version, children)
    return {
        "id": str(version.id),
        "organisation_id": str(version.organisation_id),
        "agent_id": str(version.agent_id),
        "version_no": version.version_no,
        "status": version.status,
        "kind": version.kind,
        "parent_version_id": str(version.parent_version_id) if version.parent_version_id else None,
        "harness": version.harness,
        "model_class": version.model_class,
        "model_backend_id": str(version.model_backend_id) if version.model_backend_id else None,
        "prompt_template": version.prompt_template,
        "agent_commands": list(version.agent_commands) if version.agent_commands is not None else None,
        "token_budget": version.token_budget,
        "parameter_schema_id": str(version.parameter_schema_id) if version.parameter_schema_id else None,
        "input_schema_id": str(version.input_schema_id) if version.input_schema_id else None,
        "input_schema_version": version.input_schema_version,
        "output_schema_id": str(version.output_schema_id) if version.output_schema_id else None,
        "output_schema_version": version.output_schema_version,
        "schema_profile": version.schema_profile,
        "required_environment_capabilities": list(version.required_environment_capabilities or []),
        "permissions_json": dict(version.permissions_json or {}),
        "resolved_json": resolved,
        "resolved_digest": version.resolved_digest,
        "bundle_digest": version.bundle_digest,
        "source": version.source,
        "created_by": str(version.created_by) if version.created_by else None,
        "published_by": str(version.published_by) if version.published_by else None,
        "published_at": _agent_version_iso(version.published_at),
        "created_at": _agent_version_iso(version.created_at),
        "updated_at": _agent_version_iso(version.updated_at),
        "snippets": [
            {
                "snippet_version_id": str(row.snippet_version_id),
                "mode": row.mode,
                "target_key": row.target_key,
                "ordinal": row.ordinal,
            }
            for row in children.snippets
        ],
        "files": [{"path": row.path, "mode": row.mode or "include", "content": row.content, "sha256": row.sha256} for row in children.files],
        "mcp_servers": [
            {
                "mcp_server_id": str(row.mcp_server_id),
                "mode": row.mode or "include",
                "tools_hash": row.tools_hash,
                "allowed_tools": list(row.allowed_tools_json) if row.allowed_tools_json is not None else None,
            }
            for row in children.mcp_servers
        ],
        "secret_refs": secret_rows,
    }


async def _require_agent(session: Any, agent_id: uuid.UUID, org_id: uuid.UUID) -> Any:
    agent = await get_agent(session, agent_id, org_id=org_id)
    if agent is None:
        raise AgentNotFoundError("Agent not found")
    return agent


@mcp.tool(description="List versions of an agent with optional status filter and cursor pagination.")
@_RETRY_DB
@agent_mcp_tool("list_agent_versions", "Failed to list agent versions")
async def list_agent_versions(
    agent_id: str,
    status: str | None = None,
    cursor: str | None = None,
    limit: int = 20,
) -> dict[str, Any]:
    org_id = _ctx_org_id_val()
    aid, aid_err = _parse_uuid_param(agent_id, "agent_id")
    if aid_err:
        return aid_err
    if status is not None and status not in AGENT_VERSION_STATUSES:
        return {"error": "validation_failed", "detail": "Invalid version status filter"}
    lim = max(1, min(limit, 100))
    async with _session(org_id) as s:
        await _require_agent(s, aid, org_id)
        page = await db_list_agent_versions(
            s,
            org_id=org_id,
            agent_id=aid,
            status=status,
            cursor=cursor,
            limit=lim,
        )
        children = await children_for_versions(s, org_id=org_id, version_ids=[item.id for item in page.items])
        items = [_agent_version_dict(item, children[item.id]) for item in page.items]
    return {"items": items, "total": page.total, "next_cursor": page.next_cursor, "has_more": bool(page.has_more)}


@mcp.tool(description="Get one agent version including its composition children and digests.")
@_RETRY_DB
@agent_mcp_tool("get_agent_version", "Failed to get agent version")
async def get_agent_version(agent_id: str, version_id: str) -> dict[str, Any]:
    org_id = _ctx_org_id_val()
    aid, aid_err = _parse_uuid_param(agent_id, "agent_id")
    if aid_err:
        return aid_err
    vid, vid_err = _parse_uuid_param(version_id, "version_id")
    if vid_err:
        return vid_err
    async with _session(org_id) as s:
        version = await db_get_agent_version(s, vid, org_id=org_id)
        if version is None or version.agent_id != aid:
            return {"error": "not_found", "detail": "Agent version not found"}
        children = await children_for_version(s, org_id=org_id, version_id=version.id)
        return _agent_version_dict(version, children)


@mcp.tool(description="Create a draft agent version from a definition object matching the REST create payload.")
@mcp_audited("api_access_mcp", "agent_version", fail_closed=False)
@_RETRY_DB
@agent_mcp_tool("create_agent_version", "Failed to create agent version")
async def create_agent_version(agent_id: str, definition: dict[str, Any]) -> dict[str, Any]:
    org_id = _ctx_org_id_val()
    account_id = _ctx_user_id_val()
    aid, aid_err = _parse_uuid_param(agent_id, "agent_id")
    if aid_err:
        return aid_err
    if not isinstance(definition, dict):
        return {"error": "validation_failed", "detail": "definition must be an object"}
    async with _session(org_id) as s:
        secret_use_denial = _secret_use_denial()
        version, children = await create_draft_version_service(
            s,
            org_id=org_id,
            account_id=account_id,
            agent_id=aid,
            payload=definition,
            secret_use_allowed=secret_use_denial is None,
            secret_use_denial=secret_use_denial,
        )
        await s.refresh(version)
        return _agent_version_dict(version, children)


@mcp.tool(description="Edit a draft agent version; supplied child-collection keys replace those collections.")
@mcp_audited("api_access_mcp", "agent_version", fail_closed=False)
@_RETRY_DB
@agent_mcp_tool("update_agent_version", "Failed to update agent version")
async def update_agent_version(agent_id: str, version_id: str, updates: dict[str, Any]) -> dict[str, Any]:
    org_id = _ctx_org_id_val()
    account_id = _ctx_user_id_val()
    aid, aid_err = _parse_uuid_param(agent_id, "agent_id")
    if aid_err:
        return aid_err
    vid, vid_err = _parse_uuid_param(version_id, "version_id")
    if vid_err:
        return vid_err
    if not isinstance(updates, dict) or not updates:
        return {"error": "validation_failed", "detail": "updates must be a non-empty object"}
    async with _session(org_id) as s:
        secret_use_denial = _secret_use_denial()
        version, children = await update_draft_version_service(
            s,
            org_id=org_id,
            account_id=account_id,
            agent_id=aid,
            version_id=vid,
            payload=updates,
            secret_use_allowed=secret_use_denial is None,
            secret_use_denial=secret_use_denial,
        )
        await s.refresh(version)
        return _agent_version_dict(version, children)


@mcp.tool(description="Publish a draft agent version, persisting resolved and bundle digests.")
@mcp_audited("api_access_mcp", "agent_version", fail_closed=True)
@_RETRY_DB
@agent_mcp_tool("publish_agent_version", "Failed to publish agent version")
async def publish_agent_version(agent_id: str, version_id: str) -> dict[str, Any]:
    org_id = _ctx_org_id_val()
    account_id = _ctx_user_id_val()
    aid, aid_err = _parse_uuid_param(agent_id, "agent_id")
    if aid_err:
        return aid_err
    vid, vid_err = _parse_uuid_param(version_id, "version_id")
    if vid_err:
        return vid_err
    async with _session(org_id) as s:
        version = await publish_agent_version_service(
            s,
            org_id=org_id,
            account_id=account_id,
            agent_id=aid,
            version_id=vid,
        )
        children = await children_for_version(s, org_id=org_id, version_id=version.id)
        await s.refresh(version)
        return _agent_version_dict(version, children)


@mcp.tool(description="Archive a published agent version.")
@mcp_audited("api_access_mcp", "agent_version", fail_closed=True)
@_RETRY_DB
@agent_mcp_tool("archive_agent_version", "Failed to archive agent version")
async def archive_agent_version(agent_id: str, version_id: str) -> dict[str, Any]:
    org_id = _ctx_org_id_val()
    account_id = _ctx_user_id_val()
    aid, aid_err = _parse_uuid_param(agent_id, "agent_id")
    if aid_err:
        return aid_err
    vid, vid_err = _parse_uuid_param(version_id, "version_id")
    if vid_err:
        return vid_err
    async with _session(org_id) as s:
        version = await archive_agent_version_service(
            s,
            org_id=org_id,
            account_id=account_id,
            agent_id=aid,
            version_id=vid,
        )
        children = await children_for_version(s, org_id=org_id, version_id=version.id)
        await s.refresh(version)
        return _agent_version_dict(version, children)


@mcp.tool(description="Preview a draft or version with per-field provenance and both digests.")
@_RETRY_DB
@agent_mcp_tool("preview_agent_version", "Failed to preview agent version")
async def preview_agent_version(agent_id: str, version_id: str) -> dict[str, Any]:
    org_id = _ctx_org_id_val()
    aid, aid_err = _parse_uuid_param(agent_id, "agent_id")
    if aid_err:
        return aid_err
    vid, vid_err = _parse_uuid_param(version_id, "version_id")
    if vid_err:
        return vid_err
    async with _session(org_id) as s:
        resolution = await preview_agent_version_service(
            s,
            org_id=org_id,
            agent_id=aid,
            version_id=vid,
        )
        return {
            "resolved_json": mask_resolution_json(resolution.resolved_json),
            "resolved_digest": resolution.resolved_digest,
            "bundle_digest": resolution.bundle_digest,
            "provenance": dict(resolution.provenance),
        }


@mcp.tool(description="Export a published agent version's deterministic flattened .farna file tree.")
@_RETRY_DB
@agent_mcp_tool("export_agent_version", "Failed to export agent version")
async def export_agent_version(
    agent_id: str,
    version: str | None = None,
    export_format: str = "farna",
) -> dict[str, Any]:
    org_id = _ctx_org_id_val()
    aid, aid_err = _parse_uuid_param(agent_id, "agent_id")
    if aid_err:
        return aid_err
    try:
        account_id = _ctx_user_id_val()
    except Exception:
        account_id = None
    try:
        actor_role = _ctx_role_val()
    except Exception:
        actor_role = None
    async with _session(org_id) as s:
        return await export_agent_version_service(
            s,
            org_id=org_id,
            agent_id=aid,
            version_ref=version,
            export_format=export_format,
            account_id=account_id,
            actor_role=actor_role,
        )
