"""Unit tests for Farna Agents snippet and agent-version MCP tools (real SQLite)."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.exc import OperationalError, ProgrammingError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from farna.api.mcp_tools import farna_agent_versions, farna_snippets
from farna.api.mcp_tools.agents import create_agent, list_agents
from farna.core.mcp.scope_validator import MCPAuthorizationError
from farna.db.models.audit_event import AuditEvent
from farna.settings import get_settings
from tests.unit.api.farna_agents_db import (
    ACCOUNT_ID,
    ORG_ID,
    WORKSPACE_ID,
    create_test_engine,
    seed_agent,
    seed_mcp_server,
    seed_secret,
    seed_workspace,
    session_factory,
)

_M_TOOLS_HASH = "c" * 64


@pytest_asyncio.fixture
async def engine() -> AsyncIterator[AsyncEngine]:
    test_engine = await create_test_engine()
    yield test_engine
    await test_engine.dispose()


@pytest.fixture
def registry(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    path = tmp_path / "model-management.json"
    path.write_text('{"classes": {"builder": {"model": "gpt-test"}}}', encoding="utf-8")
    monkeypatch.setattr(get_settings(), "model_class_registry_path", str(path))


@pytest.fixture
def mcp_env(engine: AsyncEngine) -> Any:
    factory = session_factory(engine)

    @asynccontextmanager
    async def fake_session(org_id: uuid.UUID) -> AsyncIterator[AsyncSession]:
        async with factory() as session, session.begin():
            yield session

    patches = [
        patch("farna.core.audit_coverage._shared_session_factory", return_value=factory),
        patch("farna.api.mcp_server._session", new=fake_session),
        patch("farna.api.mcp_server._ctx_org_id_val", return_value=ORG_ID),
        patch("farna.api.mcp_server._ctx_user_id_val", return_value=ACCOUNT_ID),
        patch("farna.api.mcp_server._ctx_role_val", return_value="admin"),
        patch("farna.api.mcp_server.validate_current_auth", new=AsyncMock(return_value=True)),
        patch("farna.api.mcp_server._check_agent_tool_scope", new=lambda *_a, **_k: None),
    ]
    for patcher in patches:
        patcher.start()
    yield factory
    for patcher in reversed(patches):
        patcher.stop()


async def _seed_agent(session: AsyncSession) -> Any:
    return await seed_agent(session)


async def test_snippet_tools_end_to_end(mcp_env: Any, registry: None) -> None:
    folder = await farna_snippets.create_snippet_folder(name="Guides", workspace_id=str(WORKSPACE_ID))
    assert folder["name"] == "Guides"
    assert folder["workspace_id"] == str(WORKSPACE_ID)
    child = await farna_snippets.create_snippet_folder(name="Python", parent_id=folder["id"], workspace_id=str(WORKSPACE_ID))
    assert child["parent_id"] == folder["id"]
    folders = await farna_snippets.list_snippet_folders()
    assert len(folders["items"]) == 2
    filtered_folders = await farna_snippets.list_snippet_folders(workspace_id=str(WORKSPACE_ID))
    assert len(filtered_folders["items"]) == 2
    assert (await farna_snippets.list_snippet_folders(workspace_id="bad"))["error"] == "invalid_id"
    missing_folder_workspace = await farna_snippets.create_snippet_folder(name="Missing Workspace")
    assert missing_folder_workspace["error"] == "workspace_required"
    bad_folder_workspace = await farna_snippets.create_snippet_folder(name="Bad Workspace", workspace_id="bad")
    assert bad_folder_workspace["error"] == "invalid_id"
    updated_folder = await farna_snippets.update_snippet_folder(child["id"], name="Python Guides")
    assert updated_folder["name"] == "Python Guides"
    wrong = await farna_snippets.update_snippet_folder("not-a-uuid")
    assert wrong["error"] == "invalid_id"
    bad_parent_update = await farna_snippets.update_snippet_folder(child["id"], parent_id="not-a-uuid")
    assert bad_parent_update["error"] == "invalid_id"
    reparented = await farna_snippets.update_snippet_folder(child["id"], parent_id=folder["id"])
    assert reparented["parent_id"] == folder["id"]
    missing = await farna_snippets.update_snippet_folder(str(uuid.uuid4()), name="Missing")
    assert missing["error"] == "not_found"
    bad_parent = await farna_snippets.create_snippet_folder(name="Orphan", parent_id="bad", workspace_id=str(WORKSPACE_ID))
    assert bad_parent["error"] == "invalid_id"

    async with mcp_env() as session, session.begin():
        other_workspace = await seed_workspace(session, name="Second")
    other_folder = await farna_snippets.create_snippet_folder(name="Guides", workspace_id=str(other_workspace.id))
    assert other_folder["workspace_id"] == str(other_workspace.id)
    crossed = await farna_snippets.create_snippet_folder(name="Child", parent_id=other_folder["id"], workspace_id=str(WORKSPACE_ID))
    assert crossed["error"] == "validation_failed"
    assert "different workspace" in crossed["detail"]

    created = await farna_snippets.create_snippet(
        name="House Style",
        slug="house-style",
        kind="role",
        workspace_id=str(WORKSPACE_ID),
        folder_id=child["id"],
        snippet_body="Review first.",
        tags=["python"],
    )
    assert created["slug"] == "house-style"
    assert created["workspace_id"] == str(WORKSPACE_ID)
    assert created["visibility"] == "org"
    assert created["latest_version"]["version_no"] == 1
    missing_workspace = await farna_snippets.create_snippet(name="No Workspace", slug="no-workspace-mcp", kind="role")
    assert missing_workspace["error"] == "workspace_required"
    bad_workspace = await farna_snippets.create_snippet(name="Bad Workspace", slug="bad-workspace-mcp", kind="role", workspace_id="not-a-uuid")
    assert bad_workspace["error"] == "invalid_id"
    listed = await farna_snippets.list_snippets(folder_id=child["id"], tag="python", search="house")
    assert listed["total"] == 1
    assert (await farna_snippets.list_snippets(search="x" * 101))["error"] == "validation_failed"
    assert (await farna_snippets.list_snippets(folder_id="bad"))["error"] == "invalid_id"
    fetched = await farna_snippets.get_snippet(created["id"])
    assert fetched["id"] == created["id"]
    assert (await farna_snippets.get_snippet("bad"))["error"] == "invalid_id"
    assert (await farna_snippets.get_snippet(str(uuid.uuid4())))["error"] == "not_found"
    updated = await farna_snippets.update_snippet(created["id"], name="Renamed", folder_id=child["id"])
    assert updated["name"] == "Renamed"
    assert (await farna_snippets.update_snippet("bad"))["error"] == "invalid_id"
    assert (await farna_snippets.update_snippet(str(uuid.uuid4()), name="Missing"))["error"] == "not_found"
    assert (await farna_snippets.update_snippet(created["id"], folder_id="bad"))["error"] == "invalid_id"
    second = await farna_snippets.create_snippet_version(created["id"], snippet_body="Second body.")
    assert second["version_no"] == 2
    other_snippet = await farna_snippets.create_snippet(name="Other", slug="other-mcp", kind="role", workspace_id=str(WORKSPACE_ID), snippet_body="Other.")
    other_version_id = other_snippet["latest_version"]["id"]
    bad_folder = await farna_snippets.create_snippet(name="Bad", slug="bad-folder", kind="role", folder_id="bad")
    assert bad_folder["error"] == "invalid_id"
    assert (await farna_snippets.create_snippet_version("bad", snippet_body="x"))["error"] == "invalid_id"
    versions = await farna_snippets.list_snippet_versions(created["id"], limit=1)
    assert versions["has_more"] is True
    assert (await farna_snippets.list_snippet_versions("bad"))["error"] == "invalid_id"
    by_number = await farna_snippets.get_snippet_version(created["id"], "1")
    assert by_number["version_no"] == 1
    by_id = await farna_snippets.get_snippet_version(created["id"], second["id"])
    assert by_id["id"] == second["id"]
    assert (await farna_snippets.get_snippet_version(created["id"], "bad"))["error"] == "validation_failed"
    assert (await farna_snippets.get_snippet_version(created["id"], "99"))["error"] == "not_found"
    assert (await farna_snippets.get_snippet_version(created["id"], str(uuid.uuid4())))["error"] == "not_found"
    assert (await farna_snippets.get_snippet_version(created["id"], other_version_id))["error"] == "not_found"
    assert (await farna_snippets.get_snippet_version("bad", "1"))["error"] == "invalid_id"
    tagged = await farna_snippets.set_snippet_tags(created["id"], ["fresh"])
    assert tagged["tags"] == ["fresh"]
    assert (await farna_snippets.set_snippet_tags("bad", []))["error"] == "invalid_id"
    assert (await farna_snippets.set_snippet_tags(str(uuid.uuid4()), []))["error"] == "not_found"
    tag = await farna_snippets.create_tag(name="style")
    assert tag["name"] == "style"
    tags = await farna_snippets.list_tags()
    assert any(item["name"] == "style" for item in tags["items"])
    deleted_tag = await farna_snippets.delete_tag(tag["id"])
    assert deleted_tag["status"] == "deleted"
    assert (await farna_snippets.delete_tag("bad"))["error"] == "invalid_id"
    assert (await farna_snippets.delete_tag(str(uuid.uuid4())))["error"] == "not_found"
    conflict_folder = await farna_snippets.delete_snippet_folder(child["id"])
    assert conflict_folder["error"] == "conflict"
    assert (await farna_snippets.delete_snippet_folder("bad"))["error"] == "invalid_id"
    deleted = await farna_snippets.delete_snippet(created["id"])
    assert deleted["status"] == "deleted"
    assert (await farna_snippets.delete_snippet("bad"))["error"] == "invalid_id"
    assert (await farna_snippets.delete_snippet(str(uuid.uuid4())))["error"] == "not_found"
    assert (await farna_snippets.delete_snippet_folder(child["id"]))["status"] == "deleted"
    assert (await farna_snippets.delete_snippet_folder("bad"))["error"] == "invalid_id"
    assert (await farna_snippets.delete_snippet_folder(str(uuid.uuid4())))["error"] == "not_found"
    assert (await farna_snippets.delete_snippet_folder(folder["id"]))["status"] == "deleted"


async def test_snippet_tools_errors_and_auth_branches(mcp_env: Any) -> None:
    with patch("farna.api.mcp_server.validate_current_auth", new=AsyncMock(return_value=False)):
        result = await farna_snippets.list_snippets()
    assert result["error"] == "auth_expired"
    with patch("farna.api.mcp_server._check_agent_tool_scope", side_effect=MCPAuthorizationError("denied")):
        result = await farna_snippets.list_snippets()
    assert result["error"] == "insufficient_scope"
    with patch("farna.api.mcp_server._ctx_org_id_val", side_effect=RuntimeError("boom")):
        result = await farna_snippets.list_snippets()
    assert result["error"] == "server_error"
    with patch.object(farna_snippets, "db_list_snippets", side_effect=ProgrammingError("SELECT", {}, Exception("missing"))):
        result = await farna_snippets.list_snippets()
    assert result["error"] == "migration_required"
    with patch.object(farna_snippets, "db_list_snippets", side_effect=RuntimeError("boom")):
        result = await farna_snippets.list_snippets()
    assert result["error"] == "server_error"


async def test_agent_version_tools_end_to_end(engine: AsyncEngine, mcp_env: Any, registry: None) -> None:
    factory = mcp_env
    async with factory() as session, session.begin():
        await _seed_agent(session)
    created_agent = await create_agent(
        name="MCP Harness",
        prompt_template="Prompt",
        workspace_id=str(WORKSPACE_ID),
        kind="harness",
        slug="mcp-harness",
    )
    assert created_agent["name"] == "MCP Harness"
    no_slug_agent = await create_agent(name="No Slug MCP", prompt_template="Prompt", workspace_id=str(WORKSPACE_ID))
    assert no_slug_agent["name"] == "No Slug MCP"
    all_agents = await list_agents()
    assert all_agents["total"] >= 1
    listed_agents = await list_agents(kind="harness")
    assert any(item["name"] == "MCP Harness" for item in listed_agents["data"])
    assert (await create_agent(name="Bad", prompt_template="P", workspace_id=str(WORKSPACE_ID), kind="bogus"))["error"] == "validation_failed"
    assert (await create_agent(name="Bad", prompt_template="P", workspace_id=str(WORKSPACE_ID), slug="Bad Slug"))["error"] == "validation_failed"
    assert (await list_agents(kind="bogus"))["error"] == "validation_failed"
    harness_agent = next(item for item in listed_agents["data"] if item["name"] == "MCP Harness")

    snippet = await farna_snippets.create_snippet(name="Role", slug="role-mcp", kind="role", workspace_id=str(WORKSPACE_ID), snippet_body="Role body.")
    no_body = await farna_snippets.create_snippet(name="No Body", slug="no-body-mcp", kind="role", workspace_id=str(WORKSPACE_ID))
    assert no_body["latest_version"] is None
    definition = {
        "harness": "opencodev1",
        "model_class": "builder",
        "permissions_json": {"read": "allow"},
        "required_environment_capabilities": ["harness:opencodev1"],
        "snippets": [{"mode": "include", "target_key": "role", "snippet_version_id": snippet["latest_version"]["id"], "ordinal": 0}],
    }
    version = await farna_agent_versions.create_agent_version(harness_agent["id"], definition)
    assert version["status"] == "draft"
    assert (await farna_agent_versions.create_agent_version("bad", definition))["error"] == "invalid_id"
    assert (await farna_agent_versions.create_agent_version(str(uuid.uuid4()), definition))["error"] == "not_found"
    assert (await farna_agent_versions.create_agent_version(harness_agent["id"], "not-a-dict"))["error"] == "validation_failed"
    assert (await farna_agent_versions.create_agent_version(harness_agent["id"], {"unknown": 1}))["error"] == "validation_failed"
    listed = await farna_agent_versions.list_agent_versions(harness_agent["id"], status="draft")
    assert listed["total"] == 1
    assert (await farna_agent_versions.list_agent_versions("bad"))["error"] == "invalid_id"
    assert (await farna_agent_versions.list_agent_versions(harness_agent["id"], status="bad"))["error"] == "validation_failed"
    assert (await farna_agent_versions.list_agent_versions(str(uuid.uuid4())))["error"] == "not_found"
    fetched = await farna_agent_versions.get_agent_version(harness_agent["id"], version["id"])
    assert fetched["id"] == version["id"]
    assert "bundle_text" not in fetched
    assert (await farna_agent_versions.get_agent_version("bad", version["id"]))["error"] == "invalid_id"
    assert (await farna_agent_versions.get_agent_version(harness_agent["id"], "bad"))["error"] == "invalid_id"
    assert (await farna_agent_versions.get_agent_version(harness_agent["id"], str(uuid.uuid4())))["error"] == "not_found"
    updated = await farna_agent_versions.update_agent_version(harness_agent["id"], version["id"], {"permissions_json": {"read": "deny"}})
    assert updated["permissions_json"] == {"read": "deny"}
    assert (await farna_agent_versions.update_agent_version("bad", version["id"], {"model_class": "builder"}))["error"] == "invalid_id"
    assert (await farna_agent_versions.update_agent_version(harness_agent["id"], "bad", {"model_class": "builder"}))["error"] == "invalid_id"
    assert (await farna_agent_versions.update_agent_version(harness_agent["id"], version["id"], {}))["error"] == "validation_failed"
    assert (await farna_agent_versions.update_agent_version(harness_agent["id"], version["id"], "bad"))["error"] == "validation_failed"
    assert (await farna_agent_versions.update_agent_version(harness_agent["id"], str(uuid.uuid4()), {"model_class": "builder"}))["error"] == "not_found"
    preview = await farna_agent_versions.preview_agent_version(harness_agent["id"], version["id"])
    assert preview["provenance"]["version"]["versionId"] == version["id"]
    assert (await farna_agent_versions.preview_agent_version("bad", version["id"]))["error"] == "invalid_id"
    assert (await farna_agent_versions.preview_agent_version(harness_agent["id"], "bad"))["error"] == "invalid_id"
    assert (await farna_agent_versions.preview_agent_version(harness_agent["id"], str(uuid.uuid4())))["error"] == "not_found"
    published = await farna_agent_versions.publish_agent_version(harness_agent["id"], version["id"])
    assert published["status"] == "published"
    assert "bundle_text" not in published
    assert published["resolved_digest"] == preview["resolved_digest"]
    assert (await farna_agent_versions.publish_agent_version("bad", version["id"]))["error"] == "invalid_id"
    assert (await farna_agent_versions.publish_agent_version(harness_agent["id"], "bad"))["error"] == "invalid_id"
    assert (await farna_agent_versions.publish_agent_version(harness_agent["id"], str(uuid.uuid4())))["error"] == "not_found"
    assert (await farna_agent_versions.publish_agent_version(harness_agent["id"], version["id"]))["error"] == "conflict"
    exported = await farna_agent_versions.export_agent_version(harness_agent["id"])
    assert exported["bundle_digest"] == published["bundle_digest"]
    assert exported["files"]
    async with mcp_env() as session, session.begin():
        mcp_exports = (await session.execute(select(AuditEvent).where(AuditEvent.organisation_id == ORG_ID, AuditEvent.event_type == "agent_exported"))).scalars().all()
        mcp_export_events = list(mcp_exports)
        coarse_exports = (
            (
                await session.execute(
                    select(AuditEvent).where(
                        AuditEvent.organisation_id == ORG_ID,
                        AuditEvent.payload_json["tool"].as_string() == "export_agent_version",
                    )
                )
            )
            .scalars()
            .all()
        )
    assert len(mcp_export_events) == 1
    first_mcp_export = mcp_export_events[0]
    assert first_mcp_export.resource_id == uuid.UUID(version["id"])
    assert first_mcp_export.account_id == ACCOUNT_ID
    assert first_mcp_export.payload_json == {
        "agent_id": harness_agent["id"],
        "agent_version_id": version["id"],
        "version_no": 1,
        "bundle_digest": published["bundle_digest"],
    }
    assert not list(coarse_exports)
    assert (await farna_agent_versions.export_agent_version(harness_agent["id"], version="1"))["agent_version_id"] == version["id"]
    assert (await farna_agent_versions.export_agent_version(harness_agent["id"], export_format="json"))["error"] == "validation_failed"
    assert (await farna_agent_versions.export_agent_version("bad"))["error"] == "invalid_id"
    assert (await farna_agent_versions.export_agent_version(str(uuid.uuid4())))["error"] == "not_found"
    archived = await farna_agent_versions.archive_agent_version(harness_agent["id"], version["id"])
    assert archived["status"] == "archived"
    assert (await farna_agent_versions.archive_agent_version("bad", version["id"]))["error"] == "invalid_id"
    assert (await farna_agent_versions.archive_agent_version(harness_agent["id"], "bad"))["error"] == "invalid_id"
    assert (await farna_agent_versions.archive_agent_version(harness_agent["id"], str(uuid.uuid4())))["error"] == "not_found"
    assert (await farna_agent_versions.archive_agent_version(harness_agent["id"], version["id"]))["error"] == "conflict"


async def test_agent_version_tools_errors_and_auth_branches(mcp_env: Any) -> None:
    with patch("farna.api.mcp_server.validate_current_auth", new=AsyncMock(return_value=False)):
        assert (await farna_agent_versions.list_agent_versions("00000000-0000-0000-0000-000000000001"))["error"] == "auth_expired"
    with patch("farna.api.mcp_server._check_agent_tool_scope", side_effect=MCPAuthorizationError("denied")):
        assert (await farna_agent_versions.list_agent_versions("00000000-0000-0000-0000-000000000001"))["error"] == "insufficient_scope"
    with patch.object(farna_agent_versions, "_require_agent", new=AsyncMock(return_value=MagicMock())):
        with patch.object(farna_agent_versions, "db_list_agent_versions", side_effect=ProgrammingError("SELECT", {}, Exception("missing"))):
            assert (await farna_agent_versions.list_agent_versions("00000000-0000-0000-0000-000000000001"))["error"] == "migration_required"
        with patch.object(farna_agent_versions, "db_list_agent_versions", side_effect=RuntimeError("boom")):
            assert (await farna_agent_versions.list_agent_versions("00000000-0000-0000-0000-000000000001"))["error"] == "server_error"
    with patch.object(farna_agent_versions, "db_get_agent_version", side_effect=RuntimeError("boom")):
        assert (await farna_agent_versions.get_agent_version("00000000-0000-0000-0000-000000000001", "00000000-0000-0000-0000-000000000002"))["error"] == "server_error"


async def test_mcp_source_rejection_cursor_errors_and_kind_pagination(mcp_env: Any, registry: None) -> None:
    factory = mcp_env
    async with factory() as session, session.begin():
        first = await seed_agent(session, name="Filter One", slug="filter-one")
        first.created_at = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)
        second = await seed_agent(session, name="Filter Two", slug="filter-two")
        second.created_at = datetime(2026, 1, 1, 12, 0, 1, tzinfo=UTC)
    first_page = await list_agents(kind="harness", limit=1)
    assert len(first_page["data"]) == 1
    assert first_page["has_more"] is True
    assert first_page["next_cursor"]
    second_page = await list_agents(kind="harness", cursor=first_page["next_cursor"], limit=1)
    assert len(second_page["data"]) == 1
    assert second_page["data"][0]["id"] != first_page["data"][0]["id"]
    assert (await list_agents(kind="harness", cursor="notacursor"))["error"] == "validation_failed"

    all_snippets = await farna_snippets.create_snippet(name="Cursor", slug="cursor-tool", kind="role", workspace_id=str(WORKSPACE_ID), snippet_body="Body.")
    assert (await farna_snippets.list_snippets(cursor="notacursor"))["error"] == "validation_failed"
    assert (await farna_snippets.list_snippet_versions(all_snippets["id"], cursor="notacursor"))["error"] == "validation_failed"

    listed = await list_agents(kind="harness", limit=1)
    agent_id = listed["data"][0]["id"]
    assert (await farna_agent_versions.list_agent_versions(agent_id, cursor="notacursor"))["error"] == "validation_failed"
    for source in ("migration", "library", "import", "authored"):
        rejected = await farna_agent_versions.create_agent_version(
            agent_id,
            {
                "harness": "opencodev1",
                "model_class": "builder",
                "permissions_json": {"read": "allow"},
                "required_environment_capabilities": ["harness:opencodev1"],
                "source": source,
            },
        )
        assert rejected["error"] == "validation_failed"
    draft = await farna_agent_versions.create_agent_version(
        agent_id,
        {
            "harness": "opencodev1",
            "model_class": "builder",
            "permissions_json": {"read": "allow"},
            "required_environment_capabilities": ["harness:opencodev1"],
        },
    )
    update_source = await farna_agent_versions.update_agent_version(
        agent_id,
        draft["id"],
        {"source": "migration"},
    )
    assert update_source["error"] == "validation_failed"


async def test_mcp_remove_modes_and_denial_audit(mcp_env: Any, registry: None) -> None:
    factory = mcp_env
    async with factory() as session, session.begin():
        agent = await seed_agent(session, name="Remove Agent", slug="remove-agent")
        server = await seed_mcp_server(session, tools_hash=_M_TOOLS_HASH)
        await seed_secret(session, "OPENAI_KEY")
    definition = {
        "harness": "opencodev1",
        "model_class": "builder",
        "permissions_json": {"read": "allow"},
        "required_environment_capabilities": ["harness:opencodev1"],
        "files": [{"path": "skill/review/SKILL.md", "content": "---\nkind: skill\nid: review\ndescription: Reviews\n---\n\nBody.\n"}],
        "mcp_servers": [{"mcp_server_id": str(server.id), "tools_hash": _M_TOOLS_HASH}],
        "secret_refs": [{"env_var": "OPENAI_API_KEY", "secret_key": "secretref://OPENAI_KEY"}],
    }
    parent = await farna_agent_versions.create_agent_version(str(agent.id), definition)
    published_parent = await farna_agent_versions.publish_agent_version(str(agent.id), parent["id"])
    assert published_parent["status"] == "published"
    child = await farna_agent_versions.create_agent_version(
        str(agent.id),
        {
            "parent_version_id": parent["id"],
            "permissions_json": {"read": "allow"},
            "required_environment_capabilities": ["harness:opencodev1"],
            "files": [{"path": "skill/review/SKILL.md", "mode": "remove"}],
            "mcp_servers": [{"mcp_server_id": str(server.id), "mode": "remove"}],
            "secret_refs": [{"env_var": "OPENAI_API_KEY", "mode": "remove"}],
        },
    )
    assert child["files"][0]["mode"] == "remove"
    preview = await farna_agent_versions.preview_agent_version(str(agent.id), child["id"])
    assert not preview["resolved_json"]["files"]
    assert not preview["resolved_json"]["mcpServers"]
    assert not preview["resolved_json"]["secretRefs"]
    published_child = await farna_agent_versions.publish_agent_version(str(agent.id), child["id"])
    assert published_child["status"] == "published"

    async with factory() as session, session.begin():
        unbound_mcp = (await session.execute(select(AuditEvent).where(AuditEvent.organisation_id == ORG_ID, AuditEvent.event_type == "agent_mcp_unbound"))).scalars().all()
        unbound_secret = (await session.execute(select(AuditEvent).where(AuditEvent.organisation_id == ORG_ID, AuditEvent.event_type == "agent_secret_ref_unbound"))).scalars().all()
    assert len(unbound_mcp) == 1
    assert len(unbound_secret) == 1

    with (
        patch("farna.api.mcp_server._check_agent_tool_scope", side_effect=MCPAuthorizationError("denied")),
        patch("farna.core.audit_coverage._shared_session_factory", return_value=factory),
    ):
        denied = await farna_snippets.list_snippets()
    assert denied["error"] == "insufficient_scope"
    async with factory() as session, session.begin():
        denials = (await session.execute(select(AuditEvent).where(AuditEvent.organisation_id == ORG_ID, AuditEvent.event_type == "permission_denied"))).scalars().all()
    assert len(denials) == 1
    assert denials[0].payload_json["tool"] == "list_snippets"
    assert denials[0].payload_json["permission"] == "snippet.list"
    assert denials[0].payload_json["surface"] == "mcp"
    assert denials[0].account_id == ACCOUNT_ID


async def test_mcp_agent_version_malformed_nested_shapes_are_validation_failed(mcp_env: Any, registry: None) -> None:
    factory = mcp_env
    async with factory() as session, session.begin():
        agent = await seed_agent(session, name="Shape Agent", slug="shape-agent")
    base = {
        "harness": "opencodev1",
        "model_class": "builder",
        "permissions_json": {"read": "allow"},
        "required_environment_capabilities": ["harness:opencodev1"],
    }
    bad_definitions = [
        {**base, "files": "not-a-list"},
        {**base, "files": {"path": "skill/review/SKILL.md"}},
        {**base, "files": ["not-an-object"]},
        {**base, "mcp_servers": [123]},
        {**base, "secret_refs": [[]]},
        {**base, "snippets": {"target_key": "x"}},
    ]
    for definition in bad_definitions:
        result = await farna_agent_versions.create_agent_version(str(agent.id), definition)
        assert result["error"] == "validation_failed", result
    draft = await farna_agent_versions.create_agent_version(str(agent.id), base)
    assert draft["status"] == "draft"
    for updates in bad_definitions:
        result = await farna_agent_versions.update_agent_version(str(agent.id), draft["id"], updates)
        assert result["error"] == "validation_failed", result


async def test_mcp_agent_version_secret_refs_require_secret_use_permission(mcp_env: Any, registry: None) -> None:
    from farna.api.mcp_server import _ctx_key_grants

    factory = mcp_env
    async with factory() as session, session.begin():
        agent = await seed_agent(session, name="Secret Gate MCP", slug="secret-gate-mcp")
        await seed_secret(session, "OPENAI_KEY")
    definition = {
        "harness": "opencodev1",
        "model_class": "builder",
        "permissions_json": {"read": "allow"},
        "required_environment_capabilities": ["harness:opencodev1"],
        "secret_refs": [{"env_var": "OPENAI_API_KEY", "secret_key": "secretref://OPENAI_KEY"}],
    }

    token = _ctx_key_grants.set(frozenset({"agent.update"}))
    try:
        denied_create = await farna_agent_versions.create_agent_version(str(agent.id), definition)
        assert denied_create["error"] == "secret_use_required"
        assert "secret.use" in denied_create["detail"]
        listed = await farna_agent_versions.list_agent_versions(str(agent.id))
        assert listed["total"] == 0
    finally:
        _ctx_key_grants.reset(token)

    token = _ctx_key_grants.set(frozenset({"agent.update", "secret.use"}))
    try:
        created = await farna_agent_versions.create_agent_version(str(agent.id), definition)
        assert created["status"] == "draft"
        assert created["secret_refs"][0]["env_var"] == "OPENAI_API_KEY"
        version_id = created["id"]
    finally:
        _ctx_key_grants.reset(token)

    token = _ctx_key_grants.set(frozenset({"agent.update"}))
    try:
        denied_update = await farna_agent_versions.update_agent_version(
            str(agent.id),
            version_id,
            {"secret_refs": [{"env_var": "OTHER_API_KEY", "secret_key": "secretref://OPENAI_KEY", "purpose": "changed"}]},
        )
        assert denied_update["error"] == "secret_use_required"
        assert "secret.use" in denied_update["detail"]
    finally:
        _ctx_key_grants.reset(token)

    token = _ctx_key_grants.set(frozenset({"agent.update", "secret.use"}))
    try:
        fetched = await farna_agent_versions.get_agent_version(str(agent.id), version_id)
        assert fetched["secret_refs"][0]["purpose"] is None
    finally:
        _ctx_key_grants.reset(token)


async def test_mcp_agent_version_empty_secret_refs_allowed_without_secret_use_grant(mcp_env: Any, registry: None) -> None:
    from farna.api.mcp_server import _ctx_key_grants

    factory = mcp_env
    async with factory() as session, session.begin():
        agent = await seed_agent(session, name="Empty Secret Gate MCP", slug="empty-secret-gate-mcp")
    definition = {
        "harness": "opencodev1",
        "model_class": "builder",
        "permissions_json": {"read": "allow"},
        "required_environment_capabilities": ["harness:opencodev1"],
        "secret_refs": [],
    }
    token = _ctx_key_grants.set(frozenset({"agent.update"}))
    try:
        created = await farna_agent_versions.create_agent_version(str(agent.id), definition)
        assert created["status"] == "draft", created
        assert not created["secret_refs"]
        updated = await farna_agent_versions.update_agent_version(str(agent.id), created["id"], {"secret_refs": []})
        assert updated.get("error") is None, updated
    finally:
        _ctx_key_grants.reset(token)


async def test_mcp_agent_version_and_snippet_secret_use_denied(mcp_env: Any, registry: None) -> None:
    from farna.api import mcp_server
    from farna.api.mcp_tools import farna_agent_versions, farna_snippets

    factory = mcp_env
    async with factory() as session, session.begin():
        agent = await seed_agent(session, name="Restricted Agent", slug="restricted-agent")
    token = mcp_server._ctx_key_grants.set(frozenset({"agent.update", "agent.list", "snippet.manage", "snippet.list"}))
    try:
        denied_version = await farna_agent_versions.create_agent_version(
            str(agent.id),
            {
                "harness": "opencodev1",
                "model_class": "builder",
                "permissions_json": {"read": "allow"},
                "required_environment_capabilities": ["harness:opencodev1"],
                "secret_refs": [{"env_var": "OPENAI_API_KEY", "secret_key": "secretref://OPENAI_KEY"}],
            },
        )
        assert denied_version["error"] == "secret_use_required"
        denied_snippet = await farna_snippets.create_snippet(
            name="Secret Snippet",
            slug="secret-snippet",
            kind="guidance",
            workspace_id=str(WORKSPACE_ID),
            snippet_body="Use {{ secrets.SNIP }}",
        )
        assert denied_snippet["error"] == "secret_use_required"
    finally:
        mcp_server._ctx_key_grants.reset(token)


async def test_agent_mcp_tool_propagates_operational_error(monkeypatch: pytest.MonkeyPatch) -> None:
    from farna.api.mcp_tools._farna_agents import agent_mcp_tool

    async def failing() -> dict[str, Any]:
        raise OperationalError("SELECT 1", {}, Exception("database unavailable"))

    wrapped = agent_mcp_tool("test.operational_error", "Operation failed")(failing)
    monkeypatch.setattr("farna.api.mcp_server.validate_current_auth", AsyncMock(return_value=True))
    monkeypatch.setattr("farna.api.mcp_tools._patch_surface._check_agent_tool_scope", lambda *_args, **_kwargs: None)
    with pytest.raises(OperationalError):
        await wrapped()
