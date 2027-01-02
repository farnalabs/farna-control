"""Snippet library MCP tools."""

from __future__ import annotations

import uuid
from typing import Any

from farna.api.mcp_audit import mcp_audited
from farna.api.mcp_server import (
    _RETRY_DB,
    _parse_optional_uuid,
    mcp,
)
from farna.api.mcp_tools._farna_agents import agent_mcp_tool, secret_use_actor_from_mcp
from farna.api.mcp_tools._patch_surface import (
    _ctx_org_id_val,
    _ctx_role_val,
    _ctx_user_id_val,
    _parse_uuid_param,
    _session,
)
from farna.core.agent_snippet_service import (
    create_folder_service,
    create_snippet_service,
    create_snippet_version_service,
    create_tag_service,
    delete_folder_service,
    delete_snippet_service,
    delete_tag_service,
    get_snippet_or_404,
    set_snippet_tags_service,
    update_folder_service,
    update_snippet_service,
)
from farna.db.crud.snippet import (
    get_snippet_version as db_get_snippet_version,
)
from farna.db.crud.snippet import (
    get_snippet_version_by_id as db_get_snippet_version_by_id,
)
from farna.db.crud.snippet import (
    latest_versions_for_snippets,
)
from farna.db.crud.snippet import (
    list_snippet_versions as db_list_snippet_versions,
)
from farna.db.crud.snippet import (
    list_snippets as db_list_snippets,
)
from farna.db.crud.snippet_folder import list_snippet_folders as db_list_snippet_folders
from farna.db.crud.tag import list_tags as db_list_tags
from farna.db.crud.tag import tags_for_snippet, tags_for_snippets
from farna.db.models.snippet import Snippet, SnippetFolder, SnippetVersion, Tag


def _snippet_iso(value: Any) -> str | None:
    return value.isoformat() if value is not None else None


def _snippet_version_dict(version: SnippetVersion) -> dict[str, Any]:
    return {
        "id": str(version.id),
        "organisation_id": str(version.organisation_id),
        "snippet_id": str(version.snippet_id),
        "version_no": version.version_no,
        "body": version.body,
        "body_sha256": version.body_sha256,
        "config_json": dict(version.config_json or {}),
        "created_by": str(version.created_by) if version.created_by else None,
        "created_at": _snippet_iso(version.created_at),
    }


def _snippet_dict(snippet: Snippet, *, tags: list[str], latest: SnippetVersion | None) -> dict[str, Any]:
    return {
        "id": str(snippet.id),
        "organisation_id": str(snippet.organisation_id),
        "folder_id": str(snippet.folder_id) if snippet.folder_id else None,
        "name": snippet.name,
        "slug": snippet.slug,
        "kind": snippet.kind,
        "visibility": snippet.visibility,
        "owner_team_id": str(snippet.owner_team_id) if snippet.owner_team_id else None,
        "workspace_id": str(snippet.workspace_id) if snippet.workspace_id else None,
        "tags": tags,
        "latest_version": _snippet_version_dict(latest) if latest is not None else None,
        "created_at": _snippet_iso(snippet.created_at),
        "updated_at": _snippet_iso(snippet.updated_at),
    }


def _folder_dict(folder: SnippetFolder) -> dict[str, Any]:
    return {
        "id": str(folder.id),
        "organisation_id": str(folder.organisation_id),
        "name": folder.name,
        "parent_id": str(folder.parent_id) if folder.parent_id else None,
        "workspace_id": str(folder.workspace_id) if folder.workspace_id else None,
        "created_at": _snippet_iso(folder.created_at),
        "updated_at": _snippet_iso(folder.updated_at),
    }


def _tag_dict(tag: Tag) -> dict[str, Any]:
    return {
        "id": str(tag.id),
        "organisation_id": str(tag.organisation_id),
        "name": tag.name,
        "created_at": _snippet_iso(tag.created_at),
        "updated_at": _snippet_iso(tag.updated_at),
    }


def _parse_or_error(value: str, field: str) -> tuple[uuid.UUID | None, dict[str, Any] | None]:
    return _parse_uuid_param(value, field)


@mcp.tool(description="List snippets in the organisation with folder, tag, search and cursor filters.")
@_RETRY_DB
@agent_mcp_tool("list_snippets", "Failed to list snippets")
async def list_snippets(
    folder_id: str | None = None,
    tag: str | None = None,
    search: str | None = None,
    cursor: str | None = None,
    limit: int = 20,
    workspace_id: str | None = None,
) -> dict[str, Any]:
    org_id = _ctx_org_id_val()
    parsed_folder, folder_err = _parse_or_error(folder_id, "folder_id") if folder_id else (None, None)
    if folder_err:
        return folder_err
    parsed_workspace_id, workspace_err = _parse_optional_uuid(workspace_id, "workspace_id")
    if workspace_err is not None:
        return workspace_err
    lim = max(1, min(limit, 100))
    async with _session(org_id) as s:
        if parsed_workspace_id is not None:
            from farna.db.crud.workspace import require_workspace_open

            await require_workspace_open(
                s,
                workspace_id=parsed_workspace_id,
                org_id=org_id,
                account_id=_ctx_user_id_val(),
                org_role=_ctx_role_val(),
            )
        page = await db_list_snippets(
            s,
            org_id=org_id,
            folder_id=parsed_folder,
            tag_name=tag,
            search=search,
            cursor=cursor,
            limit=lim,
            workspace_id=parsed_workspace_id,
        )
        ids = [item.id for item in page.items]
        tags = await tags_for_snippets(s, org_id=org_id, snippet_ids=ids)
        latest = await latest_versions_for_snippets(s, org_id=org_id, snippet_ids=ids)
        items = [_snippet_dict(item, tags=tags.get(item.id, []), latest=latest.get(item.id)) for item in page.items]
    return {"items": items, "total": page.total, "next_cursor": page.next_cursor, "has_more": bool(page.has_more)}


@mcp.tool(description="Get a single snippet with its tags and latest version.")
@_RETRY_DB
@agent_mcp_tool("get_snippet", "Failed to get snippet")
async def get_snippet(snippet_id: str) -> dict[str, Any]:
    org_id = _ctx_org_id_val()
    sid, sid_err = _parse_uuid_param(snippet_id, "snippet_id")
    if sid_err:
        return sid_err
    async with _session(org_id) as s:
        snippet = await get_snippet_or_404(s, sid, org_id=org_id)
        tag_rows = await tags_for_snippet(s, org_id=org_id, snippet_id=sid)
        latest = await latest_versions_for_snippets(s, org_id=org_id, snippet_ids=[sid])
        return _snippet_dict(snippet, tags=[t.name for t in tag_rows], latest=latest.get(sid))


@mcp.tool(description="Create a snippet identity, optionally with its first immutable version and tags.")
@mcp_audited("api_access_mcp", "snippet", fail_closed=False)
@_RETRY_DB
@agent_mcp_tool("create_snippet", "Failed to create snippet")
async def create_snippet(
    name: str,
    slug: str,
    kind: str,
    workspace_id: str | None = None,
    folder_id: str | None = None,
    snippet_body: str | None = None,
    config_json: dict[str, Any] | None = None,
    tags: list[str] | None = None,
) -> dict[str, Any]:
    org_id = _ctx_org_id_val()
    account_id = _ctx_user_id_val()
    parsed_folder, folder_err = _parse_or_error(folder_id, "folder_id") if folder_id else (None, None)
    if folder_err:
        return folder_err
    parsed_workspace_id, workspace_err = _parse_optional_uuid(workspace_id, "workspace_id")
    if workspace_err is not None:
        return workspace_err
    if parsed_workspace_id is None:
        return {"error": "workspace_required", "detail": "workspace_id is required"}
    from farna.db.crud.workspace import require_workspace_open

    async with _session(org_id) as s:
        await require_workspace_open(
            s,
            workspace_id=parsed_workspace_id,
            org_id=org_id,
            account_id=account_id,
            org_role=_ctx_role_val(),
        )
        snippet, version, tag_rows = await create_snippet_service(
            s,
            org_id=org_id,
            workspace_id=parsed_workspace_id,
            account_id=account_id,
            name=name,
            slug=slug,
            kind=kind,
            folder_id=parsed_folder,
            body=snippet_body,
            config_json=config_json,
            tags=tags,
            secret_use_actor=secret_use_actor_from_mcp(),
        )
        await s.refresh(snippet)
        if version is not None:
            await s.refresh(version)
        return _snippet_dict(snippet, tags=[t.name for t in tag_rows], latest=version)


@mcp.tool(description="Update a snippet's name or folder.")
@mcp_audited("api_access_mcp", "snippet", fail_closed=False)
@_RETRY_DB
@agent_mcp_tool("update_snippet", "Failed to update snippet")
async def update_snippet(
    snippet_id: str,
    name: str | None = None,
    folder_id: str | None = None,
) -> dict[str, Any]:
    org_id = _ctx_org_id_val()
    account_id = _ctx_user_id_val()
    sid, sid_err = _parse_uuid_param(snippet_id, "snippet_id")
    if sid_err:
        return sid_err
    updates: dict[str, Any] = {}
    if name is not None:
        updates["name"] = name
    if folder_id is not None:
        parsed_folder, folder_err = _parse_uuid_param(folder_id, "folder_id")
        if folder_err:
            return folder_err
        updates["folder_id"] = parsed_folder
    async with _session(org_id) as s:
        snippet = await get_snippet_or_404(s, sid, org_id=org_id)
        updated = await update_snippet_service(
            s,
            org_id=org_id,
            account_id=account_id,
            snippet=snippet,
            updates=updates,
        )
        tag_rows = await tags_for_snippet(s, org_id=org_id, snippet_id=sid)
        latest = await latest_versions_for_snippets(s, org_id=org_id, snippet_ids=[sid])
        await s.refresh(updated)
        return _snippet_dict(updated, tags=[t.name for t in tag_rows], latest=latest.get(sid))


@mcp.tool(description="Delete a snippet when no agent version references it.")
@mcp_audited("api_access_mcp", "snippet", fail_closed=True)
@_RETRY_DB
@agent_mcp_tool("delete_snippet", "Failed to delete snippet")
async def delete_snippet(snippet_id: str) -> dict[str, Any]:
    org_id = _ctx_org_id_val()
    account_id = _ctx_user_id_val()
    sid, sid_err = _parse_uuid_param(snippet_id, "snippet_id")
    if sid_err:
        return sid_err
    async with _session(org_id) as s:
        snippet = await get_snippet_or_404(s, sid, org_id=org_id)
        await delete_snippet_service(s, org_id=org_id, account_id=account_id, snippet=snippet)
    return {"status": "deleted", "snippet_id": str(sid)}


@mcp.tool(description="Create the next immutable version of a snippet.")
@mcp_audited("api_access_mcp", "snippet_version", fail_closed=False)
@_RETRY_DB
@agent_mcp_tool("create_snippet_version", "Failed to create snippet version")
async def create_snippet_version(
    snippet_id: str,
    snippet_body: str,
    config_json: dict[str, Any] | None = None,
) -> dict[str, Any]:
    org_id = _ctx_org_id_val()
    account_id = _ctx_user_id_val()
    sid, sid_err = _parse_uuid_param(snippet_id, "snippet_id")
    if sid_err:
        return sid_err
    async with _session(org_id) as s:
        snippet = await get_snippet_or_404(s, sid, org_id=org_id)
        version = await create_snippet_version_service(
            s,
            org_id=org_id,
            account_id=account_id,
            snippet=snippet,
            body=snippet_body,
            config_json=config_json,
            secret_use_actor=secret_use_actor_from_mcp(),
        )
        await s.refresh(version)
        return _snippet_version_dict(version)


@mcp.tool(description="List the immutable versions of a snippet.")
@_RETRY_DB
@agent_mcp_tool("list_snippet_versions", "Failed to list snippet versions")
async def list_snippet_versions(
    snippet_id: str,
    cursor: str | None = None,
    limit: int = 20,
) -> dict[str, Any]:
    org_id = _ctx_org_id_val()
    sid, sid_err = _parse_uuid_param(snippet_id, "snippet_id")
    if sid_err:
        return sid_err
    lim = max(1, min(limit, 100))
    async with _session(org_id) as s:
        await get_snippet_or_404(s, sid, org_id=org_id)
        page = await db_list_snippet_versions(s, org_id=org_id, snippet_id=sid, cursor=cursor, limit=lim)
        items = [_snippet_version_dict(item) for item in page.items]
    return {"items": items, "total": page.total, "next_cursor": page.next_cursor, "has_more": bool(page.has_more)}


@mcp.tool(description="Get one snippet version by number or UUID.")
@_RETRY_DB
@agent_mcp_tool("get_snippet_version", "Failed to get snippet version")
async def get_snippet_version(snippet_id: str, version: str) -> dict[str, Any]:
    org_id = _ctx_org_id_val()
    sid, sid_err = _parse_uuid_param(snippet_id, "snippet_id")
    if sid_err:
        return sid_err
    async with _session(org_id) as s:
        await get_snippet_or_404(s, sid, org_id=org_id)
        row: SnippetVersion | None
        if version.isdigit():
            row = await db_get_snippet_version(s, sid, int(version), org_id=org_id)
        else:
            try:
                vid = uuid.UUID(version)
            except ValueError:
                return {"error": "validation_failed", "detail": "version must be a number or UUID"}
            row = await db_get_snippet_version_by_id(s, vid, org_id=org_id)
            if row is not None and row.snippet_id != sid:
                row = None
        if row is None:
            return {"error": "not_found", "detail": "Snippet version not found"}
        return _snippet_version_dict(row)


@mcp.tool(description="Replace the tags attached to a snippet, creating missing tags by name.")
@mcp_audited("api_access_mcp", "snippet", fail_closed=False)
@_RETRY_DB
@agent_mcp_tool("set_snippet_tags", "Failed to set snippet tags")
async def set_snippet_tags(snippet_id: str, tags: list[str]) -> dict[str, Any]:
    org_id = _ctx_org_id_val()
    account_id = _ctx_user_id_val()
    sid, sid_err = _parse_uuid_param(snippet_id, "snippet_id")
    if sid_err:
        return sid_err
    async with _session(org_id) as s:
        snippet = await get_snippet_or_404(s, sid, org_id=org_id)
        tag_rows = await set_snippet_tags_service(
            s,
            org_id=org_id,
            account_id=account_id,
            snippet=snippet,
            names=list(tags),
        )
        return {"snippet_id": str(sid), "tags": [tag.name for tag in tag_rows]}


@mcp.tool(description="List snippet folders in the organisation, optionally filtered by workspace.")
@_RETRY_DB
@agent_mcp_tool("list_snippet_folders", "Failed to list snippet folders")
async def list_snippet_folders(workspace_id: str | None = None) -> dict[str, Any]:
    org_id = _ctx_org_id_val()
    parsed_workspace_id, workspace_err = _parse_optional_uuid(workspace_id, "workspace_id")
    if workspace_err is not None:
        return workspace_err
    async with _session(org_id) as s:
        if parsed_workspace_id is not None:
            from farna.db.crud.workspace import require_workspace_open

            await require_workspace_open(
                s,
                workspace_id=parsed_workspace_id,
                org_id=org_id,
                account_id=_ctx_user_id_val(),
                org_role=_ctx_role_val(),
            )
        folders = await db_list_snippet_folders(s, org_id=org_id, workspace_id=parsed_workspace_id)
        return {"items": [_folder_dict(folder) for folder in folders]}


@mcp.tool(description="Create a snippet folder in a workspace.")
@mcp_audited("api_access_mcp", "snippet_folder", fail_closed=False)
@_RETRY_DB
@agent_mcp_tool("create_snippet_folder", "Failed to create snippet folder")
async def create_snippet_folder(name: str, parent_id: str | None = None, workspace_id: str | None = None) -> dict[str, Any]:
    org_id = _ctx_org_id_val()
    account_id = _ctx_user_id_val()
    parsed_parent, parent_err = _parse_or_error(parent_id, "parent_id") if parent_id else (None, None)
    if parent_err:
        return parent_err
    parsed_workspace_id, workspace_err = _parse_optional_uuid(workspace_id, "workspace_id")
    if workspace_err is not None:
        return workspace_err
    if parsed_workspace_id is None:
        return {"error": "workspace_required", "detail": "workspace_id is required"}
    from farna.db.crud.workspace import require_workspace_open

    async with _session(org_id) as s:
        await require_workspace_open(
            s,
            workspace_id=parsed_workspace_id,
            org_id=org_id,
            account_id=account_id,
            org_role=_ctx_role_val(),
        )
        folder = await create_folder_service(
            s,
            org_id=org_id,
            workspace_id=parsed_workspace_id,
            account_id=account_id,
            name=name,
            parent_id=parsed_parent,
        )
        await s.refresh(folder)
        return _folder_dict(folder)


@mcp.tool(description="Update a snippet folder's name or parent.")
@mcp_audited("api_access_mcp", "snippet_folder", fail_closed=False)
@_RETRY_DB
@agent_mcp_tool("update_snippet_folder", "Failed to update snippet folder")
async def update_snippet_folder(
    folder_id: str,
    name: str | None = None,
    parent_id: str | None = None,
) -> dict[str, Any]:
    org_id = _ctx_org_id_val()
    account_id = _ctx_user_id_val()
    fid, fid_err = _parse_uuid_param(folder_id, "folder_id")
    if fid_err:
        return fid_err
    updates: dict[str, Any] = {}
    if name is not None:
        updates["name"] = name
    if parent_id is not None:
        parsed_parent, parent_err = _parse_uuid_param(parent_id, "parent_id")
        if parent_err:
            return parent_err
        updates["parent_id"] = parsed_parent
    async with _session(org_id) as s:
        folder = await update_folder_service(
            s,
            org_id=org_id,
            account_id=account_id,
            folder_id=fid,
            updates=updates,
        )
        await s.refresh(folder)
        return _folder_dict(folder)


@mcp.tool(description="Delete an unreferenced snippet folder.")
@mcp_audited("api_access_mcp", "snippet_folder", fail_closed=True)
@_RETRY_DB
@agent_mcp_tool("delete_snippet_folder", "Failed to delete snippet folder")
async def delete_snippet_folder(folder_id: str) -> dict[str, Any]:
    org_id = _ctx_org_id_val()
    account_id = _ctx_user_id_val()
    fid, fid_err = _parse_uuid_param(folder_id, "folder_id")
    if fid_err:
        return fid_err
    async with _session(org_id) as s:
        await delete_folder_service(s, org_id=org_id, account_id=account_id, folder_id=fid)
    return {"status": "deleted", "folder_id": str(fid)}


@mcp.tool(description="List snippet tags in the organisation.")
@_RETRY_DB
@agent_mcp_tool("list_tags", "Failed to list tags")
async def list_tags() -> dict[str, Any]:
    org_id = _ctx_org_id_val()
    async with _session(org_id) as s:
        tags = await db_list_tags(s, org_id=org_id)
        return {"items": [_tag_dict(tag) for tag in tags]}


@mcp.tool(description="Create a snippet tag in the organisation vocabulary.")
@mcp_audited("api_access_mcp", "tag", fail_closed=False)
@_RETRY_DB
@agent_mcp_tool("create_tag", "Failed to create tag")
async def create_tag(name: str) -> dict[str, Any]:
    org_id = _ctx_org_id_val()
    account_id = _ctx_user_id_val()
    async with _session(org_id) as s:
        tag = await create_tag_service(s, org_id=org_id, account_id=account_id, name=name)
        await s.refresh(tag)
        return _tag_dict(tag)


@mcp.tool(description="Delete a snippet tag and detach it from snippets.")
@mcp_audited("api_access_mcp", "tag", fail_closed=True)
@_RETRY_DB
@agent_mcp_tool("delete_tag", "Failed to delete tag")
async def delete_tag(tag_id: str) -> dict[str, Any]:
    org_id = _ctx_org_id_val()
    account_id = _ctx_user_id_val()
    tid, tid_err = _parse_uuid_param(tag_id, "tag_id")
    if tid_err:
        return tid_err
    async with _session(org_id) as s:
        await delete_tag_service(s, org_id=org_id, account_id=account_id, tag_id=tid)
    return {"status": "deleted", "tag_id": str(tid)}
