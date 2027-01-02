"""Unit tests for Farna Agents snippet and agent-version services (real SQLite)."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from typing import Any

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from farna.core import agent_version_service
from farna.core.agent_snippet_service import (
    create_folder_service,
    create_snippet_service,
    create_snippet_version_service,
    create_tag_service,
    delete_folder_service,
    delete_snippet_service,
    delete_tag_service,
    set_snippet_tags_service,
    update_folder_service,
    update_snippet_service,
)
from farna.core.agent_version_service import (
    archive_agent_version_service,
    export_agent_version_service,
    mask_resolution_json,
    mask_version_artifacts,
    preview_agent_version_service,
)
from farna.core.agent_version_service import (
    create_draft_version_service as _create_draft_version_service,
)
from farna.core.agent_version_service import (
    publish_agent_version_service as _publish_agent_version_service,
)
from farna.core.agent_version_service import (
    update_draft_version_service as _update_draft_version_service,
)
from farna.core.model_class_registry import ModelClassResolutionError
from farna.core.secret_use import SecretUseActor
from farna.db.crud.agent_errors import AgentConflictError, AgentNotFoundError, AgentValidationError
from farna.db.crud.agent_query import list_agents_by_kind
from farna.db.crud.agent_version import (
    children_for_version,
    children_for_versions,
    get_agent_version,
    list_agent_versions,
)
from farna.db.crud.snippet import (
    create_snippet as crud_create_snippet,
)
from farna.db.crud.snippet import (
    create_snippet_version as crud_create_snippet_version,
)
from farna.db.crud.snippet import (
    delete_snippet as crud_delete_snippet,
)
from farna.db.crud.snippet import (
    get_snippet,
    get_snippet_version,
    get_snippet_version_by_id,
    latest_versions_for_snippets,
    list_snippet_versions,
    list_snippets,
    snippet_is_referenced,
)
from farna.db.crud.snippet import (
    update_snippet as crud_update_snippet,
)
from farna.db.crud.snippet_folder import get_snippet_folder, list_snippet_folders
from farna.db.crud.snippet_folder import update_snippet_folder as crud_update_folder
from farna.db.crud.tag import (
    create_tag,
    delete_tag,
    get_tag,
    list_tags,
    resolve_tag_ids,
    set_snippet_tags,
    tags_for_snippet,
    tags_for_snippets,
)
from farna.db.crud.tag import create_tag as crud_create_tag
from farna.db.models.mcp_server import McpServer
from farna.db.models.snippet import Snippet
from farna.settings import get_settings
from tests.unit.api.farna_agents_db import (
    ACCOUNT_ID,
    ORG_ID,
    WORKSPACE_ID,
    audit_events_for,
    create_test_engine,
    seed_agent,
    seed_mcp_server,
    seed_model_backend,
    seed_schema,
    seed_secret,
    session_factory,
)

_ADMIN_SECRET_ACTOR = SecretUseActor(organisation_id=ORG_ID, account_id=ACCOUNT_ID, org_role="admin")


async def create_draft_version_service(*args, **kwargs):
    kwargs.setdefault("secret_use_actor", _ADMIN_SECRET_ACTOR)
    return await _create_draft_version_service(*args, **kwargs)


async def update_draft_version_service(*args, **kwargs):
    kwargs.setdefault("secret_use_actor", _ADMIN_SECRET_ACTOR)
    return await _update_draft_version_service(*args, **kwargs)


async def publish_agent_version_service(*args, **kwargs):
    kwargs.setdefault("secret_use_actor", _ADMIN_SECRET_ACTOR)
    return await _publish_agent_version_service(*args, **kwargs)


HASH_A = "a" * 64
TOOLS_HASH = "b" * 64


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


def _version_payload(**overrides: object) -> dict[str, object]:
    base: dict[str, object] = {
        "harness": "opencodev1",
        "model_class": "builder",
        "permissions_json": {"read": "allow"},
        "required_environment_capabilities": ["harness:opencodev1"],
    }
    base.update(overrides)
    return base


async def _snippet_flow(session: AsyncSession) -> tuple[uuid.UUID, uuid.UUID]:
    snippet, version, tags = await create_snippet_service(
        session,
        org_id=ORG_ID,
        workspace_id=WORKSPACE_ID,
        account_id=ACCOUNT_ID,
        name="House Style",
        slug="house-style",
        kind="role",
        folder_id=None,
        body="Review the diff first.\n",
        config_json=None,
        tags=["python", "Review"],
    )
    assert version is not None
    assert [tag.name for tag in tags] == ["python", "Review"]
    return snippet.id, version.id


async def test_snippet_crud_versions_filters_and_tags(engine: AsyncEngine) -> None:
    factory = session_factory(engine)
    async with factory() as session, session.begin():
        folder = await create_folder_service(session, org_id=ORG_ID, workspace_id=WORKSPACE_ID, account_id=ACCOUNT_ID, name="Guides", parent_id=None)
        child = await create_folder_service(session, org_id=ORG_ID, workspace_id=WORKSPACE_ID, account_id=ACCOUNT_ID, name="Python", parent_id=folder.id)
        folders = await list_snippet_folders(session, org_id=ORG_ID)
        assert [item.id for item in folders] == [folder.id, child.id]
        assert (await get_snippet_folder(session, child.id, org_id=ORG_ID)).id == child.id
        updated = await update_folder_service(
            session,
            org_id=ORG_ID,
            account_id=ACCOUNT_ID,
            folder_id=child.id,
            updates={"name": "Python Guides"},
        )
        assert updated.name == "Python Guides"
        with pytest.raises(AgentValidationError):
            await update_folder_service(
                session,
                org_id=ORG_ID,
                account_id=ACCOUNT_ID,
                folder_id=folder.id,
                updates={"parent_id": child.id},
            )
        with pytest.raises(AgentValidationError):
            await update_folder_service(
                session,
                org_id=ORG_ID,
                account_id=ACCOUNT_ID,
                folder_id=folder.id,
                updates={"parent_id": folder.id},
            )
        snippet, version, tags = await create_snippet_service(
            session,
            org_id=ORG_ID,
            workspace_id=WORKSPACE_ID,
            account_id=ACCOUNT_ID,
            name="House Style",
            slug="house-style",
            kind="role",
            folder_id=child.id,
            body="Review the diff first.\r\nRun the tests.\r\n",
            config_json=None,
            tags=["python", "Review"],
        )
        assert version is not None
        assert version.version_no == 1
        assert version.body == "Review the diff first.\nRun the tests.\n"
        assert [tag.name for tag in tags] == ["python", "Review"]
        second = await create_snippet_version_service(
            session,
            org_id=ORG_ID,
            account_id=ACCOUNT_ID,
            snippet=snippet,
            body="Updated guidance.",
            config_json=None,
        )
        assert second.version_no == 2
        initial_versions = await list_snippet_versions(session, org_id=ORG_ID, snippet_id=snippet.id)
        assert len(initial_versions.items) == 2

    async with factory() as session, session.begin():
        snippet = await get_snippet(session, snippet.id, org_id=ORG_ID)
        assert snippet is not None
        assert await get_snippet_version(session, snippet.id, 1, org_id=ORG_ID) is not None
        assert await get_snippet_version_by_id(session, version.id, org_id=ORG_ID) is not None
        latest = await latest_versions_for_snippets(session, org_id=ORG_ID, snippet_ids=[snippet.id])
        assert latest[snippet.id].version_no == 2
        versions_page = await list_snippet_versions(session, org_id=ORG_ID, snippet_id=snippet.id, limit=1)
        assert len(versions_page.items) == 1
        assert versions_page.has_more is True
        if versions_page.next_cursor:
            next_page = await list_snippet_versions(
                session,
                org_id=ORG_ID,
                snippet_id=snippet.id,
                cursor=versions_page.next_cursor,
                limit=1,
            )
            assert len(next_page.items) == 1
        by_folder = await list_snippets(session, org_id=ORG_ID, folder_id=child.id)
        assert [item.id for item in by_folder.items] == [snippet.id]
        by_tag = await list_snippets(session, org_id=ORG_ID, tag_name="python")
        assert [item.id for item in by_tag.items] == [snippet.id]
        by_search = await list_snippets(session, org_id=ORG_ID, search="House%")
        assert by_search.total == 0
        by_search_name = await list_snippets(session, org_id=ORG_ID, search="house")
        assert by_search_name.total == 1
        tag_rows = await tags_for_snippet(session, org_id=ORG_ID, snippet_id=snippet.id)
        assert [tag.name for tag in tag_rows] == ["python", "Review"]
        grouped = await tags_for_snippets(session, org_id=ORG_ID, snippet_ids=[snippet.id])
        assert grouped[snippet.id] == ["python", "Review"]
        with pytest.raises(AgentValidationError):
            await list_snippets(session, org_id=ORG_ID, search="x" * 101)
        with pytest.raises(AgentValidationError):
            await list_snippets(session, org_id=ORG_ID, tag_name="")
        with pytest.raises(AgentConflictError):
            await delete_folder_service(session, org_id=ORG_ID, account_id=ACCOUNT_ID, folder_id=child.id)
        with pytest.raises(AgentConflictError):
            await delete_folder_service(session, org_id=ORG_ID, account_id=ACCOUNT_ID, folder_id=folder.id)
        updated_snippet = await update_snippet_service(
            session,
            org_id=ORG_ID,
            account_id=ACCOUNT_ID,
            snippet=snippet,
            updates={"name": "Renamed", "slug": "ignored", "folder_id": None},
        )
        assert updated_snippet.name == "Renamed"
        with pytest.raises(AgentValidationError):
            await update_snippet_service(
                session,
                org_id=ORG_ID,
                account_id=ACCOUNT_ID,
                snippet=snippet,
                updates={"folder_id": uuid.uuid4()},
            )
        tag_service_tag = await create_tag_service(session, org_id=ORG_ID, account_id=ACCOUNT_ID, name="style")
        assert tag_service_tag.name == "style"
        assert await get_tag(session, tag_service_tag.id, org_id=ORG_ID) is not None
        assert [tag.name for tag in await list_tags(session, org_id=ORG_ID)] == ["python", "Review", "style"]
        tag_ids = await resolve_tag_ids(session, org_id=ORG_ID, names=["Python", "style", "style"])
        assert len(tag_ids) == 2
        assigned = await set_snippet_tags(session, org_id=ORG_ID, snippet_id=snippet.id, names=["style"])
        assert [tag.name for tag in assigned] == ["style"]
        with pytest.raises(AgentValidationError):
            await set_snippet_tags(session, org_id=ORG_ID, snippet_id=uuid.uuid4(), names=[])
        await delete_tag(session, assigned[0].id, org_id=ORG_ID)
        assert await delete_tag(session, assigned[0].id, org_id=ORG_ID) is False
        tagged_again = await set_snippet_tags_service(
            session,
            org_id=ORG_ID,
            account_id=ACCOUNT_ID,
            snippet=snippet,
            names=["fresh"],
        )
        assert [tag.name for tag in tagged_again] == ["fresh"]
        await set_snippet_tags_service(session, org_id=ORG_ID, account_id=ACCOUNT_ID, snippet=snippet, names=[])
        await delete_snippet_service(session, org_id=ORG_ID, account_id=ACCOUNT_ID, snippet=snippet)
        assert await get_snippet(session, snippet.id, org_id=ORG_ID) is None
        await delete_folder_service(session, org_id=ORG_ID, account_id=ACCOUNT_ID, folder_id=child.id)
        await delete_folder_service(session, org_id=ORG_ID, account_id=ACCOUNT_ID, folder_id=folder.id)
        with pytest.raises(AgentNotFoundError):
            await delete_folder_service(session, org_id=ORG_ID, account_id=ACCOUNT_ID, folder_id=child.id)
        extra_tag = await create_tag(session, org_id=ORG_ID, name="orphan")
        with pytest.raises(AgentNotFoundError):
            await delete_tag_service(session, org_id=ORG_ID, account_id=ACCOUNT_ID, tag_id=uuid.uuid4())
        assert extra_tag.id is not None
    async with factory() as session, session.begin():
        events = await audit_events_for(session, event_type="snippet_created")
        assert len(events) == 1
        assert len(await audit_events_for(session, event_type="snippet_version_created")) == 2


async def test_snippet_validation_errors(engine: AsyncEngine) -> None:
    factory = session_factory(engine)
    async with factory() as session, session.begin():
        with pytest.raises(AgentValidationError):
            await create_snippet_service(
                session,
                org_id=ORG_ID,
                workspace_id=WORKSPACE_ID,
                account_id=ACCOUNT_ID,
                name="Bad",
                slug="Bad Slug",
                kind="role",
                folder_id=None,
                body="body",
                config_json=None,
                tags=None,
            )
        with pytest.raises(AgentValidationError):
            await create_snippet_service(
                session,
                org_id=ORG_ID,
                workspace_id=WORKSPACE_ID,
                account_id=ACCOUNT_ID,
                name="Bad",
                slug="bad",
                kind="role",
                folder_id=uuid.uuid4(),
                body="body",
                config_json=None,
                tags=None,
            )
        with pytest.raises(AgentValidationError):
            await create_snippet_service(
                session,
                org_id=ORG_ID,
                workspace_id=WORKSPACE_ID,
                account_id=ACCOUNT_ID,
                name="Bad",
                slug="bad",
                kind="guidance",
                folder_id=None,
                body="   ",
                config_json=None,
                tags=None,
            )
        await create_folder_service(session, org_id=ORG_ID, workspace_id=WORKSPACE_ID, account_id=ACCOUNT_ID, name="Parent", parent_id=None)
        with pytest.raises(AgentValidationError):
            await create_folder_service(session, org_id=ORG_ID, workspace_id=WORKSPACE_ID, account_id=ACCOUNT_ID, name="Child", parent_id=uuid.uuid4())
        with pytest.raises(AgentValidationError):
            await create_folder_service(session, org_id=ORG_ID, workspace_id=WORKSPACE_ID, account_id=ACCOUNT_ID, name="  ", parent_id=None)
        with pytest.raises(AgentValidationError):
            await set_snippet_tags(session, org_id=ORG_ID, snippet_id=uuid.uuid4(), names=[])
        assert await delete_tag(session, uuid.uuid4(), org_id=ORG_ID) is False


async def _make_mcp_and_secret(session: AsyncSession) -> McpServer:
    server = await seed_mcp_server(session, tools_hash=TOOLS_HASH)
    await seed_secret(session, "OPENAI_KEY")
    return server


async def test_publish_parent_child_preview_and_export(engine: AsyncEngine, registry: None) -> None:
    factory = session_factory(engine)
    async with factory() as session, session.begin():
        agent = await seed_agent(session)
        folder = await create_folder_service(session, org_id=ORG_ID, workspace_id=WORKSPACE_ID, account_id=ACCOUNT_ID, name="Guides", parent_id=None)
        _snippet, role_version, _tags = await create_snippet_service(
            session,
            org_id=ORG_ID,
            workspace_id=WORKSPACE_ID,
            account_id=ACCOUNT_ID,
            name="Role",
            slug="role-guide",
            kind="role",
            folder_id=folder.id,
            body="Base role.",
            config_json=None,
            tags=None,
        )
        guidance, guide_version, _ = await create_snippet_service(
            session,
            org_id=ORG_ID,
            workspace_id=WORKSPACE_ID,
            account_id=ACCOUNT_ID,
            name="Guide",
            slug="python-guide",
            kind="guidance",
            folder_id=folder.id,
            body="Use explicit types.",
            config_json={"load": "always"},
            tags=None,
        )
        assert role_version is not None
        assert guide_version is not None
        server = await _make_mcp_and_secret(session)
        parent, parent_children = await create_draft_version_service(
            session,
            org_id=ORG_ID,
            account_id=ACCOUNT_ID,
            agent_id=agent.id,
            payload=_version_payload(
                snippets=[
                    {"mode": "include", "target_key": "role-base", "snippet_version_id": str(role_version.id), "ordinal": 0},
                    {"mode": "include", "target_key": "guide-python", "snippet_version_id": str(guide_version.id), "ordinal": 1},
                ],
                files=[{"path": "skill/review/SKILL.md", "content": "---\nkind: skill\nid: review\ndescription: Reviews\n---\n\nRead the diff.\n"}],
                mcp_servers=[{"mcp_server_id": str(server.id), "tools_hash": TOOLS_HASH, "allowed_tools": ["list_issues"]}],
                secret_refs=[{"env_var": "OPENAI_API_KEY", "secret_key": "{{ secrets.OPENAI_KEY }}", "purpose": "model"}],
            ),
        )
        assert parent.version_no == 1
        assert len(parent_children.snippets) == 2
        published = await publish_agent_version_service(
            session,
            org_id=ORG_ID,
            account_id=ACCOUNT_ID,
            agent_id=agent.id,
            version_id=parent.id,
        )
        assert published.status == "published"
        assert published.resolved_digest is not None
        assert len(published.resolved_digest) == 64
        assert published.bundle_digest is not None
        assert len(published.bundle_digest) == 64
        assert published.bundle_text is not None
        assert "OPENAI_KEY" not in published.bundle_text
        assert "secretref" not in published.bundle_text
        mcp_rows = (await children_for_version(session, org_id=ORG_ID, version_id=parent.id)).mcp_servers
        assert mcp_rows[0].tools_hash == TOOLS_HASH
        assert agent.current_version_id == parent.id
        with pytest.raises(AgentConflictError):
            await update_draft_version_service(
                session,
                org_id=ORG_ID,
                account_id=ACCOUNT_ID,
                agent_id=agent.id,
                version_id=parent.id,
                payload={"model_class": "other"},
            )
        with pytest.raises(AgentConflictError):
            await publish_agent_version_service(
                session,
                org_id=ORG_ID,
                account_id=ACCOUNT_ID,
                agent_id=agent.id,
                version_id=parent.id,
            )
        preview = await preview_agent_version_service(session, org_id=ORG_ID, agent_id=agent.id, version_id=parent.id)
        assert preview.provenance["parent"]["versionId"] is None
        assert preview.resolved_digest == published.resolved_digest
        masked_resolved = mask_resolution_json(preview.resolved_json)
        assert masked_resolved["secretRefs"][0]["vaultKey"] == "\u2022\u2022\u2022\u2022\u2022\u2022"
        assert "\u2022\u2022\u2022\u2022\u2022\u2022" in masked_resolved["secretRefs"][0]["reference"]
        # A child extending the published parent with override, append, remove and new files.
        draft_child = await create_snippet_version_service(
            session,
            org_id=ORG_ID,
            account_id=ACCOUNT_ID,
            snippet=guidance,
            body="Use explicit types and add docstrings.",
            config_json={"load": "always"},
        )
        child_agent = await seed_agent(session, name="Python Reviewer", slug="python-reviewer")
        child, _child_children = await create_draft_version_service(
            session,
            org_id=ORG_ID,
            account_id=ACCOUNT_ID,
            agent_id=child_agent.id,
            payload=_version_payload(
                parent_version_id=str(parent.id),
                snippets=[
                    {"mode": "override", "target_key": "guide-python", "snippet_version_id": str(draft_child.id), "ordinal": 0},
                    {"mode": "remove", "target_key": "role-base", "ordinal": 1},
                ],
                files=[{"path": "skill/review/SKILL.md", "content": "---\nkind: skill\nid: review\ndescription: Reviews\n---\n\nRead the diff and tests.\n"}],
                secret_refs=[{"env_var": "OPENAI_API_KEY", "secret_key": "secretref://OPENAI_KEY"}],
            ),
        )
        assert child.version_no == 1
        child_preview = await preview_agent_version_service(session, org_id=ORG_ID, agent_id=child_agent.id, version_id=child.id)
        assert child_preview.provenance["parent"]["chain"] == [str(parent.id)]
        assert child_preview.provenance["override"]
        assert child_preview.provenance["removed"]
        child_published = await publish_agent_version_service(
            session,
            org_id=ORG_ID,
            account_id=ACCOUNT_ID,
            agent_id=child_agent.id,
            version_id=child.id,
        )
        assert child_published.status == "published"
        export = await export_agent_version_service(
            session,
            org_id=ORG_ID,
            agent_id=child_agent.id,
            version_ref=None,
            export_format="farna",
        )
        assert export["bundle_digest"] == child_published.bundle_digest
        assert export["files"]
        assert [item["slug"] for item in export["snippets"]] == ["python-guide"]
        assert export["snippets"][0] == {
            "id": str(guidance.id),
            "slug": "python-guide",
            "kind": "guidance",
            "version": 2,
            "body": draft_child.body,
            "body_sha256": draft_child.body_sha256,
            "config_json": dict(draft_child.config_json or {}),
        }
        assert export["provenance"]["snippets"] == [{"id": str(guidance.id), "version": 2}]
        stored_child = await get_agent_version(session, child.id, org_id=ORG_ID)
        assert stored_child is not None
        original_resolved = stored_child.resolved_json
        stored_child.resolved_json = {}
        await session.flush()
        fallback_export = await export_agent_version_service(
            session,
            org_id=ORG_ID,
            agent_id=child_agent.id,
            version_ref=str(child.id),
            export_format="farna",
        )
        assert [item["slug"] for item in fallback_export["snippets"]] == ["python-guide"]
        assert fallback_export["provenance"]["snippets"] == [{"id": str(guidance.id), "version": 2}]
        stored_child.resolved_json = {
            "roleSnippets": [{"snippetVersionId": str(uuid.uuid4())}],
            "guidanceSnippets": [],
        }
        await session.flush()
        missing_snippet_export = await export_agent_version_service(
            session,
            org_id=ORG_ID,
            agent_id=child_agent.id,
            version_ref=str(child.id),
            export_format="farna",
        )
        assert not missing_snippet_export["snippets"]
        assert not missing_snippet_export["provenance"]["snippets"]
        stored_child.resolved_json = original_resolved
        await session.flush()
        export_by_number = await export_agent_version_service(
            session,
            org_id=ORG_ID,
            agent_id=child_agent.id,
            version_ref="1",
            export_format="farna",
        )
        assert export_by_number["agent_version_id"] == str(child.id)
        export_by_id = await export_agent_version_service(
            session,
            org_id=ORG_ID,
            agent_id=child_agent.id,
            version_ref=str(child.id),
            export_format="farna",
        )
        assert export_by_id["agent_version_id"] == str(child.id)
        with pytest.raises(AgentValidationError):
            await export_agent_version_service(
                session,
                org_id=ORG_ID,
                agent_id=child_agent.id,
                version_ref="bad-ref",
                export_format="farna",
            )
        with pytest.raises(AgentValidationError):
            await export_agent_version_service(
                session,
                org_id=ORG_ID,
                agent_id=child_agent.id,
                version_ref=None,
                export_format="json",
            )
        with pytest.raises(AgentNotFoundError):
            await export_agent_version_service(
                session,
                org_id=ORG_ID,
                agent_id=child_agent.id,
                version_ref="99",
                export_format="farna",
            )
        parent_row = await get_agent_version(session, parent.id, org_id=ORG_ID)
        agent_row = await seed_agent(session, name="No Version", slug="no-version")
        with pytest.raises(AgentNotFoundError):
            await export_agent_version_service(
                session,
                org_id=ORG_ID,
                agent_id=agent_row.id,
                version_ref=None,
                export_format="farna",
            )
        assert parent_row is not None
        # Archive: child parent is blocked while referenced, child archives and clears current.
        with pytest.raises(AgentConflictError):
            await archive_agent_version_service(
                session,
                org_id=ORG_ID,
                account_id=ACCOUNT_ID,
                agent_id=agent.id,
                version_id=parent.id,
            )
        archived = await archive_agent_version_service(
            session,
            org_id=ORG_ID,
            account_id=ACCOUNT_ID,
            agent_id=child_agent.id,
            version_id=child.id,
        )
        assert archived.status == "archived"
        assert child_agent.current_version_id is None
        with pytest.raises(AgentConflictError):
            await archive_agent_version_service(
                session,
                org_id=ORG_ID,
                account_id=ACCOUNT_ID,
                agent_id=child_agent.id,
                version_id=child.id,
            )
        events = await audit_events_for(session, event_type="agent_version_published")
        assert len(events) == 2
        assert len(await audit_events_for(session, event_type="agent_version_archived")) == 1
        assert len(await audit_events_for(session, event_type="agent_version_created")) == 2
        assert len(await audit_events_for(session, event_type="agent_parent_pinned")) == 1
        assert len(await audit_events_for(session, event_type="agent_mcp_bound")) == 1
        assert len(await audit_events_for(session, event_type="agent_secret_ref_bound")) == 2
        assert len(await audit_events_for(session, event_type="agent_permission_changed")) == 2


async def test_draft_edit_mask_roundtrip_and_child_replacement(engine: AsyncEngine, registry: None) -> None:
    factory = session_factory(engine)
    async with factory() as session, session.begin():
        agent = await seed_agent(session)
        server = await _make_mcp_and_secret(session)
        snippet, role_version, _ = await create_snippet_service(
            session,
            org_id=ORG_ID,
            workspace_id=WORKSPACE_ID,
            account_id=ACCOUNT_ID,
            name="Role",
            slug="role-edit",
            kind="role",
            folder_id=None,
            body="Role body.",
            config_json=None,
            tags=None,
        )
        assert role_version is not None
        parent, _ = await create_draft_version_service(
            session,
            org_id=ORG_ID,
            account_id=ACCOUNT_ID,
            agent_id=agent.id,
            payload=_version_payload(
                snippets=[{"mode": "include", "target_key": "role", "snippet_version_id": str(role_version.id), "ordinal": 0}],
                secret_refs=[{"env_var": "OPENAI_API_KEY", "secret_key": "secretref://OPENAI_KEY"}],
                mcp_servers=[{"mcp_server_id": str(server.id), "tools_hash": TOOLS_HASH}],
            ),
        )
        await publish_agent_version_service(session, org_id=ORG_ID, account_id=ACCOUNT_ID, agent_id=agent.id, version_id=parent.id)
        draft, children = await create_draft_version_service(
            session,
            org_id=ORG_ID,
            account_id=ACCOUNT_ID,
            agent_id=agent.id,
            payload=_version_payload(
                parent_version_id=str(parent.id),
                secret_refs=[{"env_var": "OPENAI_API_KEY", "secret_key": "secretref://OPENAI_KEY"}],
            ),
        )
        masked_rows = mask_version_artifacts(draft, children)[1]
        assert masked_rows == [{"env_var": "OPENAI_API_KEY", "mode": "include", "secret_key": "\u2022" * 6, "purpose": None}]
        updated, updated_children = await update_draft_version_service(
            session,
            org_id=ORG_ID,
            account_id=ACCOUNT_ID,
            agent_id=agent.id,
            version_id=draft.id,
            payload={
                "model_class": "builder",
                "secret_refs": [{"env_var": "OPENAI_API_KEY", "secret_key": "\u2022" * 6, "purpose": "model"}],
                "mcp_servers": [{"mcp_server_id": str(server.id), "tools_hash": TOOLS_HASH, "allowed_tools": ["list_issues"]}],
                "files": [],
                "snippets": [
                    {"mode": "remove", "target_key": "role", "ordinal": 0},
                ],
            },
        )
        assert updated.model_class == "builder"
        assert updated_children.secret_refs[0].secret_key == "secretref://OPENAI_KEY"
        assert updated_children.secret_refs[0].purpose == "model"
        assert not updated_children.files
        assert updated_children.snippets[0].mode == "remove"
        with pytest.raises(AgentValidationError):
            await update_draft_version_service(
                session,
                org_id=ORG_ID,
                account_id=ACCOUNT_ID,
                agent_id=agent.id,
                version_id=draft.id,
                payload={"secret_refs": [{"env_var": "NEW_KEY", "secret_key": "\u2022" * 6}]},
            )
        with pytest.raises(AgentNotFoundError):
            await update_draft_version_service(
                session,
                org_id=ORG_ID,
                account_id=ACCOUNT_ID,
                agent_id=uuid.uuid4(),
                version_id=draft.id,
                payload={"model_class": "builder"},
            )
        with pytest.raises(AgentNotFoundError):
            await update_draft_version_service(
                session,
                org_id=ORG_ID,
                account_id=ACCOUNT_ID,
                agent_id=agent.id,
                version_id=uuid.uuid4(),
                payload={"model_class": "builder"},
            )
        assert snippet.id is not None


async def test_validation_failures_and_versions_listing(engine: AsyncEngine, registry: None) -> None:
    factory = session_factory(engine)
    async with factory() as session, session.begin():
        harness = await seed_agent(session)
        inline = await seed_agent(session, name="Inline", slug="inline-agent", kind="inline_llm")
        backend = await seed_model_backend(session)
        schema = await seed_schema(session)
        with pytest.raises(AgentNotFoundError):
            await create_draft_version_service(
                session,
                org_id=ORG_ID,
                account_id=ACCOUNT_ID,
                agent_id=uuid.uuid4(),
                payload=_version_payload(),
            )
        with pytest.raises(AgentValidationError):
            await create_draft_version_service(
                session,
                org_id=ORG_ID,
                account_id=ACCOUNT_ID,
                agent_id=harness.id,
                payload=_version_payload(kind="inline_llm"),
            )
        with pytest.raises(AgentValidationError):
            await create_draft_version_service(
                session,
                org_id=ORG_ID,
                account_id=ACCOUNT_ID,
                agent_id=harness.id,
                payload=_version_payload(bogus_field=1),
            )
        with pytest.raises(AgentValidationError):
            await create_draft_version_service(
                session,
                org_id=ORG_ID,
                account_id=ACCOUNT_ID,
                agent_id=harness.id,
                payload=_version_payload(harness="unsupported"),
            )
        with pytest.raises(AgentValidationError):
            await create_draft_version_service(
                session,
                org_id=ORG_ID,
                account_id=ACCOUNT_ID,
                agent_id=harness.id,
                payload=_version_payload(model_class="Bad Class"),
            )
        with pytest.raises(AgentValidationError):
            await create_draft_version_service(
                session,
                org_id=ORG_ID,
                account_id=ACCOUNT_ID,
                agent_id=harness.id,
                payload=_version_payload(model_backend_id=str(uuid.uuid4())),
            )
        with pytest.raises(AgentValidationError):
            await create_draft_version_service(
                session,
                org_id=ORG_ID,
                account_id=ACCOUNT_ID,
                agent_id=harness.id,
                payload=_version_payload(parameter_schema_id=str(uuid.uuid4())),
            )
        with pytest.raises(AgentValidationError):
            await create_draft_version_service(
                session,
                org_id=ORG_ID,
                account_id=ACCOUNT_ID,
                agent_id=harness.id,
                payload=_version_payload(input_schema_id=str(uuid.uuid4()), input_schema_version="latest"),
            )
        with pytest.raises(AgentValidationError):
            await create_draft_version_service(
                session,
                org_id=ORG_ID,
                account_id=ACCOUNT_ID,
                agent_id=harness.id,
                payload=_version_payload(schema_profile="bad"),
            )
        with pytest.raises(AgentValidationError):
            await create_draft_version_service(
                session,
                org_id=ORG_ID,
                account_id=ACCOUNT_ID,
                agent_id=harness.id,
                payload=_version_payload(required_environment_capabilities=["bad capability"]),
            )
        with pytest.raises(AgentValidationError):
            await create_draft_version_service(
                session,
                org_id=ORG_ID,
                account_id=ACCOUNT_ID,
                agent_id=harness.id,
                payload=_version_payload(permissions_json={"read": "maybe"}),
            )
        with pytest.raises(AgentValidationError):
            await create_draft_version_service(
                session,
                org_id=ORG_ID,
                account_id=ACCOUNT_ID,
                agent_id=harness.id,
                payload=_version_payload(source="unknown"),
            )
        with pytest.raises(AgentValidationError):
            await create_draft_version_service(
                session,
                org_id=ORG_ID,
                account_id=ACCOUNT_ID,
                agent_id=harness.id,
                payload=_version_payload(token_budget=0),
            )
        with pytest.raises(AgentValidationError):
            await create_draft_version_service(
                session,
                org_id=ORG_ID,
                account_id=ACCOUNT_ID,
                agent_id=harness.id,
                payload=_version_payload(agent_commands="bad"),
            )
        with pytest.raises(AgentValidationError):
            await create_draft_version_service(
                session,
                org_id=ORG_ID,
                account_id=ACCOUNT_ID,
                agent_id=harness.id,
                payload=_version_payload(prompt_template=1),
            )
        with pytest.raises(AgentValidationError):
            await create_draft_version_service(
                session,
                org_id=ORG_ID,
                account_id=ACCOUNT_ID,
                agent_id=harness.id,
                payload={"kind": "bogus"},
            )
        with pytest.raises(AgentValidationError):
            await create_draft_version_service(
                session,
                org_id=ORG_ID,
                account_id=ACCOUNT_ID,
                agent_id=harness.id,
                payload=_version_payload(parent_version_id=str(uuid.uuid4())),
            )
        with pytest.raises(AgentValidationError):
            await create_draft_version_service(
                session,
                org_id=ORG_ID,
                account_id=ACCOUNT_ID,
                agent_id=harness.id,
                payload=_version_payload(snippets=[{"mode": "include", "target_key": "r", "snippet_version_id": str(uuid.uuid4())}]),
            )
        with pytest.raises(AgentValidationError):
            await create_draft_version_service(
                session,
                org_id=ORG_ID,
                account_id=ACCOUNT_ID,
                agent_id=harness.id,
                payload=_version_payload(snippets=[{"mode": "remove", "target_key": "missing"}]),
            )
        with pytest.raises(AgentValidationError):
            await create_draft_version_service(
                session,
                org_id=ORG_ID,
                account_id=ACCOUNT_ID,
                agent_id=harness.id,
                payload=_version_payload(snippets=[{"mode": "include", "target_key": "r", "snippet_version_id": str(uuid.uuid4()), "ordinal": 0}, {"mode": "include", "target_key": "r2", "snippet_version_id": str(uuid.uuid4()), "ordinal": 0}]),
            )
        with pytest.raises(AgentValidationError):
            await create_draft_version_service(
                session,
                org_id=ORG_ID,
                account_id=ACCOUNT_ID,
                agent_id=harness.id,
                payload=_version_payload(snippets=[{"mode": "invalid", "target_key": "r"}]),
            )
        with pytest.raises(AgentValidationError):
            await create_draft_version_service(
                session,
                org_id=ORG_ID,
                account_id=ACCOUNT_ID,
                agent_id=harness.id,
                payload=_version_payload(snippets=[{"mode": "include", "target_key": "r", "snippet_version_id": str(uuid.uuid4()), "ordinal": -1}]),
            )
        with pytest.raises(AgentValidationError):
            await create_draft_version_service(
                session,
                org_id=ORG_ID,
                account_id=ACCOUNT_ID,
                agent_id=harness.id,
                payload=_version_payload(files=[{"path": "../escape.md", "content": "x"}]),
            )
        with pytest.raises(AgentValidationError):
            await create_draft_version_service(
                session,
                org_id=ORG_ID,
                account_id=ACCOUNT_ID,
                agent_id=harness.id,
                payload=_version_payload(files=[{"path": "command/run.md", "content": "ok"}, {"path": "COMMAND/run.md", "content": "ok"}]),
            )
        with pytest.raises(AgentValidationError):
            await create_draft_version_service(
                session,
                org_id=ORG_ID,
                account_id=ACCOUNT_ID,
                agent_id=harness.id,
                payload=_version_payload(files=[{"path": "command/run.md", "content": "   "}]),
            )
        with pytest.raises(AgentValidationError):
            await create_draft_version_service(
                session,
                org_id=ORG_ID,
                account_id=ACCOUNT_ID,
                agent_id=harness.id,
                payload=_version_payload(files=[{"path": "command/run.md", "content": "\ufefftext"}]),
            )
        with pytest.raises(AgentValidationError):
            await create_draft_version_service(
                session,
                org_id=ORG_ID,
                account_id=ACCOUNT_ID,
                agent_id=harness.id,
                payload=_version_payload(files=[{"path": "command/run.md", "content": "bad\x00"}]),
            )
        with pytest.raises(AgentValidationError):
            await create_draft_version_service(
                session,
                org_id=ORG_ID,
                account_id=ACCOUNT_ID,
                agent_id=harness.id,
                payload=_version_payload(files=[{"path": "command/run.md", "content": "x", "sha256": "b" * 64}]),
            )
        with pytest.raises(AgentValidationError):
            await create_draft_version_service(
                session,
                org_id=ORG_ID,
                account_id=ACCOUNT_ID,
                agent_id=harness.id,
                payload=_version_payload(files=[{"path": "command/run.md", "content": "consume ghp_abcdefghijklmnopqrstuvwxyz012345"}]),
            )
        with pytest.raises(AgentValidationError):
            await create_draft_version_service(
                session,
                org_id=ORG_ID,
                account_id=ACCOUNT_ID,
                agent_id=harness.id,
                payload=_version_payload(mcp_servers=[{"mcp_server_id": "bad-id"}]),
            )
        with pytest.raises(AgentValidationError):
            await create_draft_version_service(
                session,
                org_id=ORG_ID,
                account_id=ACCOUNT_ID,
                agent_id=harness.id,
                payload=_version_payload(mcp_servers=[{"mcp_server_id": str(uuid.uuid4())}]),
            )
        with pytest.raises(AgentValidationError):
            await create_draft_version_service(
                session,
                org_id=ORG_ID,
                account_id=ACCOUNT_ID,
                agent_id=harness.id,
                payload=_version_payload(secret_refs=[{"env_var": "BAD ENV", "secret_key": "secretref://KEY"}]),
            )
        with pytest.raises(AgentValidationError):
            await create_draft_version_service(
                session,
                org_id=ORG_ID,
                account_id=ACCOUNT_ID,
                agent_id=harness.id,
                payload=_version_payload(secret_refs=[{"env_var": "API_KEY", "secret_key": "literal"}]),
            )
        with pytest.raises(AgentValidationError):
            await create_draft_version_service(
                session,
                org_id=ORG_ID,
                account_id=ACCOUNT_ID,
                agent_id=harness.id,
                payload=_version_payload(secret_refs=[{"env_var": "API_KEY", "secret_key": "\u2022" * 6}]),
            )
        with pytest.raises(AgentValidationError):
            await create_draft_version_service(
                session,
                org_id=ORG_ID,
                account_id=ACCOUNT_ID,
                agent_id=harness.id,
                payload=_version_payload(secret_refs=[{"env_var": "API_KEY", "secret_key": "secretref://KEY", "purpose": "p" * 256}]),
            )
        with pytest.raises(AgentValidationError):
            await create_draft_version_service(
                session,
                org_id=ORG_ID,
                account_id=ACCOUNT_ID,
                agent_id=harness.id,
                payload=_version_payload(secret_refs=[{"env_var": "API_KEY", "secret_key": "secretref://A"}, {"env_var": "API_KEY", "secret_key": "secretref://B"}]),
            )
        # Valid create with schema/backend/parameter schema plus list/get pagination.
        schema2 = await seed_schema(session, name="out")
        from farna.db.models.parameter_schema import ParameterSchema

        parameter_schema = ParameterSchema(organisation_id=ORG_ID, name="params", description=None, version=1, parameters=[], account_id=ACCOUNT_ID)
        session.add(parameter_schema)
        await session.flush()
        draft, _ = await create_draft_version_service(
            session,
            org_id=ORG_ID,
            account_id=ACCOUNT_ID,
            agent_id=harness.id,
            payload=_version_payload(
                model_backend_id=str(backend.id),
                parameter_schema_id=str(parameter_schema.id),
                input_schema_id=str(schema.id),
                input_schema_version="latest",
                output_schema_id=str(schema2.id),
                schema_profile="verbatim",
                token_budget=1000,
                agent_commands=["echo hi"],
                prompt_template="prompt",
            ),
        )
        second, _ = await create_draft_version_service(
            session,
            org_id=ORG_ID,
            account_id=ACCOUNT_ID,
            agent_id=harness.id,
            payload=_version_payload(),
        )
        versions = await list_agent_versions(session, org_id=ORG_ID, agent_id=harness.id, limit=1)
        assert len(versions.items) == 1
        assert versions.has_more is True
        if versions.next_cursor:
            next_versions = await list_agent_versions(
                session,
                org_id=ORG_ID,
                agent_id=harness.id,
                cursor=versions.next_cursor,
                limit=1,
            )
            assert len(next_versions.items) == 1
        published_draft = await list_agent_versions(
            session,
            org_id=ORG_ID,
            agent_id=harness.id,
            status="published",
        )
        assert not published_draft.items
        grouped = await children_for_versions(session, org_id=ORG_ID, version_ids=[draft.id, second.id])
        assert set(grouped) == {draft.id, second.id}
        assert await get_agent_version(session, draft.id, org_id=ORG_ID) is not None
        inline_draft, _ = await create_draft_version_service(
            session,
            org_id=ORG_ID,
            account_id=ACCOUNT_ID,
            agent_id=inline.id,
            payload={"kind": "inline_llm", "model_backend_id": str(backend.id), "prompt_template": "inline prompt"},
        )
        with pytest.raises(AgentNotFoundError):
            await preview_agent_version_service(session, org_id=ORG_ID, agent_id=inline.id, version_id=uuid.uuid4())
        with pytest.raises(AgentValidationError):
            await preview_agent_version_service(session, org_id=ORG_ID, agent_id=inline.id, version_id=inline_draft.id)
        with pytest.raises(AgentValidationError):
            await publish_agent_version_service(session, org_id=ORG_ID, account_id=ACCOUNT_ID, agent_id=inline.id, version_id=inline_draft.id)
        filtered = await list_agents_by_kind(session, org_id=ORG_ID, kind="harness")
        assert {item.id for item in filtered.items} == {harness.id}
        all_agents = await list_agents_by_kind(session, org_id=ORG_ID, kind=None)
        assert len(all_agents.items) == 2
        # Tool-hash and approval failures at publish.
        server_bad = await seed_mcp_server(session, approval_status="approved", tools_hash=TOOLS_HASH)
        await seed_secret(session, "MISSING_CHECK")
        bad_mcp, _ = await create_draft_version_service(
            session,
            org_id=ORG_ID,
            account_id=ACCOUNT_ID,
            agent_id=harness.id,
            payload=_version_payload(
                harness="opencodev1",
                model_class="builder",
                mcp_servers=[{"mcp_server_id": str(server_bad.id), "tools_hash": "c" * 64}],
            ),
        )
        await session.flush()
        # Approval change after draft create fails closed at publish.
        server_bad.approval_status = "approved-stale"
        await session.flush()
        with pytest.raises(AgentValidationError):
            await publish_agent_version_service(session, org_id=ORG_ID, account_id=ACCOUNT_ID, agent_id=harness.id, version_id=bad_mcp.id)
        server_bad.approval_status = "approved"
        server_bad.tools_hash = "d" * 64
        await session.flush()
        with pytest.raises(AgentValidationError):
            await publish_agent_version_service(session, org_id=ORG_ID, account_id=ACCOUNT_ID, agent_id=harness.id, version_id=bad_mcp.id)
        missing_secret_version, _ = await create_draft_version_service(
            session,
            org_id=ORG_ID,
            account_id=ACCOUNT_ID,
            agent_id=harness.id,
            payload=_version_payload(secret_refs=[{"env_var": "API_KEY", "secret_key": "secretref://NOT_IN_VAULT"}]),
        )
        with pytest.raises(AgentValidationError):
            await publish_agent_version_service(session, org_id=ORG_ID, account_id=ACCOUNT_ID, agent_id=harness.id, version_id=missing_secret_version.id)
        no_slug = await seed_agent(session, name="No Slug", slug="temporary")
        no_slug.slug = None
        await session.flush()
        no_slug_version, _ = await create_draft_version_service(
            session,
            org_id=ORG_ID,
            account_id=ACCOUNT_ID,
            agent_id=no_slug.id,
            payload=_version_payload(),
        )
        with pytest.raises(AgentValidationError):
            await publish_agent_version_service(session, org_id=ORG_ID, account_id=ACCOUNT_ID, agent_id=no_slug.id, version_id=no_slug_version.id)
        # Referenced snippet blocks deletion.
        snippet, role_version, _ = await create_snippet_service(
            session,
            org_id=ORG_ID,
            workspace_id=WORKSPACE_ID,
            account_id=ACCOUNT_ID,
            name="Referenced",
            slug="referenced",
            kind="role",
            folder_id=None,
            body="Role.",
            config_json=None,
            tags=None,
        )
        assert role_version is not None
        await create_draft_version_service(
            session,
            org_id=ORG_ID,
            account_id=ACCOUNT_ID,
            agent_id=harness.id,
            payload=_version_payload(snippets=[{"mode": "include", "target_key": "role", "snippet_version_id": str(role_version.id), "ordinal": 0}]),
        )
        assert await snippet_is_referenced(session, snippet.id, org_id=ORG_ID) is True
        with pytest.raises(AgentConflictError):
            await delete_snippet_service(session, org_id=ORG_ID, account_id=ACCOUNT_ID, snippet=snippet)


async def test_crud_direct_validation_and_empty_paths(engine: AsyncEngine) -> None:
    factory = session_factory(engine)
    async with factory() as session, session.begin():
        with pytest.raises(AgentValidationError):
            await crud_create_snippet(session, org_id=ORG_ID, workspace_id=WORKSPACE_ID, name=" ", slug="ok", kind="role")
        with pytest.raises(AgentValidationError):
            await crud_create_snippet(session, org_id=ORG_ID, workspace_id=WORKSPACE_ID, name="ok", slug=None, kind="role")  # type: ignore[arg-type]
        with pytest.raises(AgentValidationError):
            await crud_create_snippet(session, org_id=ORG_ID, workspace_id=WORKSPACE_ID, name="ok", slug="ok", kind="other")
        assert await crud_update_snippet(session, uuid.uuid4(), {"name": "x"}, org_id=ORG_ID) is None
        created = await crud_create_snippet(session, org_id=ORG_ID, workspace_id=WORKSPACE_ID, name="ok", slug="ok-slug", kind="role")
        with pytest.raises(AgentValidationError):
            await crud_update_snippet(session, created.id, {"name": " "}, org_id=ORG_ID)
        assert await crud_delete_snippet(session, uuid.uuid4(), org_id=ORG_ID) is False
        with pytest.raises(AgentNotFoundError):
            await crud_create_snippet_version(
                session,
                org_id=ORG_ID,
                snippet_id=uuid.uuid4(),
                body="x",
                body_sha256="a" * 64,
                config_json={},
                created_by=None,
            )
        assert not await latest_versions_for_snippets(session, org_id=ORG_ID, snippet_ids=[])
        assert not await tags_for_snippets(session, org_id=ORG_ID, snippet_ids=[])
        assert not await children_for_versions(session, org_id=ORG_ID, version_ids=[])
        with pytest.raises(AgentValidationError):
            await create_tag_service(session, org_id=ORG_ID, account_id=ACCOUNT_ID, name=" ")
        folder = await create_folder_service(session, org_id=ORG_ID, workspace_id=WORKSPACE_ID, account_id=ACCOUNT_ID, name="Folder", parent_id=None)
        with pytest.raises(AgentValidationError):
            await crud_update_folder(session, folder.id, {"parent_id": uuid.uuid4()}, org_id=ORG_ID)
        with pytest.raises(AgentValidationError):
            await crud_create_tag(session, org_id=ORG_ID, name="")
        fake_snippet = Snippet(id=uuid.uuid4(), organisation_id=ORG_ID, name="Gone", slug="gone", kind="role")
        with pytest.raises(AgentNotFoundError):
            await update_snippet_service(
                session,
                org_id=ORG_ID,
                account_id=ACCOUNT_ID,
                snippet=fake_snippet,
                updates={"name": "x"},
            )
        with pytest.raises(AgentNotFoundError):
            await delete_snippet_service(
                session,
                org_id=ORG_ID,
                account_id=ACCOUNT_ID,
                snippet=fake_snippet,
            )


async def test_service_validation_branches(engine: AsyncEngine, registry: None) -> None:
    factory = session_factory(engine)
    async with factory() as session, session.begin():
        agent = await seed_agent(session)
        server = await seed_mcp_server(session, tools_hash=TOOLS_HASH)
        with pytest.raises(AgentValidationError):
            await create_draft_version_service(
                session,
                org_id=ORG_ID,
                account_id=ACCOUNT_ID,
                agent_id=agent.id,
                payload=_version_payload(required_environment_capabilities="bad"),
            )
        with pytest.raises(AgentValidationError):
            await create_draft_version_service(
                session,
                org_id=ORG_ID,
                account_id=ACCOUNT_ID,
                agent_id=agent.id,
                payload=_version_payload(permissions_json=[]),
            )
        with pytest.raises(AgentValidationError):
            await create_draft_version_service(
                session,
                org_id=ORG_ID,
                account_id=ACCOUNT_ID,
                agent_id=agent.id,
                payload=_version_payload(agent_commands=["ok", 1]),
            )
        base_draft, _ = await create_draft_version_service(
            session,
            org_id=ORG_ID,
            account_id=ACCOUNT_ID,
            agent_id=agent.id,
            payload=_version_payload(
                input_schema_id=None,
                input_schema_version=None,
                parameter_schema_id=None,
                model_backend_id=None,
                parent_version_id=None,
            ),
        )
        assert base_draft.source == "authored"
        for public_source in ("authored", "migration", "library", "import"):
            with pytest.raises(AgentValidationError):
                await create_draft_version_service(
                    session,
                    org_id=ORG_ID,
                    account_id=ACCOUNT_ID,
                    agent_id=agent.id,
                    payload=_version_payload(source=public_source),
                )
        trusted_source_draft, _ = await create_draft_version_service(
            session,
            org_id=ORG_ID,
            account_id=ACCOUNT_ID,
            agent_id=agent.id,
            payload=_version_payload(),
            source="migration",
        )
        assert trusted_source_draft.source == "migration"
        with pytest.raises(AgentValidationError):
            await update_draft_version_service(
                session,
                org_id=ORG_ID,
                account_id=ACCOUNT_ID,
                agent_id=agent.id,
                version_id=base_draft.id,
                payload={"kind": "inline_llm"},
            )
        schema = await seed_schema(session, name="schema-update")
        updated, _ = await update_draft_version_service(
            session,
            org_id=ORG_ID,
            account_id=ACCOUNT_ID,
            agent_id=agent.id,
            version_id=base_draft.id,
            payload={"input_schema_id": str(schema.id), "input_schema_version": "latest"},
        )
        updated_version_only, _ = await update_draft_version_service(
            session,
            org_id=ORG_ID,
            account_id=ACCOUNT_ID,
            agent_id=agent.id,
            version_id=base_draft.id,
            payload={"input_schema_version": "latest"},
        )
        assert updated.input_schema_id == schema.id
        assert updated_version_only.input_schema_version == "latest"
        for bad_snippets in (
            [{"mode": "include", "target_key": "", "snippet_version_id": str(uuid.uuid4())}],
            [{"mode": "include", "target_key": "r", "snippet_version_id": str(uuid.uuid4()), "ordinal": 0}, {"mode": "append", "target_key": "r2", "snippet_version_id": str(uuid.uuid4()), "ordinal": 0}],
            [{"mode": "include", "target_key": "r"}],
        ):
            with pytest.raises(AgentValidationError):
                await create_draft_version_service(
                    session,
                    org_id=ORG_ID,
                    account_id=ACCOUNT_ID,
                    agent_id=agent.id,
                    payload=_version_payload(snippets=bad_snippets),
                )
        snippet, version, _ = await create_snippet_service(
            session,
            org_id=ORG_ID,
            workspace_id=WORKSPACE_ID,
            account_id=ACCOUNT_ID,
            name="Temp",
            slug="temp-snippet",
            kind="role",
            folder_id=None,
            body="Body.",
            config_json=None,
            tags=None,
        )
        assert version is not None
        await delete_snippet_service(session, org_id=ORG_ID, account_id=ACCOUNT_ID, snippet=snippet)
        with pytest.raises(AgentValidationError):
            await create_draft_version_service(
                session,
                org_id=ORG_ID,
                account_id=ACCOUNT_ID,
                agent_id=agent.id,
                payload=_version_payload(snippets=[{"mode": "include", "target_key": "deleted", "snippet_version_id": str(version.id), "ordinal": 0}]),
            )
        for bad_files in (
            [{"path": "command/run.md", "content": 123}],
            [{"path": "command/run.md", "content": "\ud800"}],
            [{"path": "command/run.md", "content": "x" * (512 * 1024 + 1)}],
            [{"path": "command/run.md", "content": "same"}, {"path": "command/run.md", "content": "same"}],
        ):
            with pytest.raises(AgentValidationError):
                await create_draft_version_service(
                    session,
                    org_id=ORG_ID,
                    account_id=ACCOUNT_ID,
                    agent_id=agent.id,
                    payload=_version_payload(files=bad_files),
                )
        for bad_mcp in (
            [{"mcp_server_id": str(server.id)}, {"mcp_server_id": str(server.id)}],
            [{"mcp_server_id": str(server.id), "tools_hash": "short"}],
            [{"mcp_server_id": str(server.id), "allowed_tools": "not-a-list"}],
            [{"mcp_server_id": str(server.id), "allowed_tools": ["a", "a"]}],
        ):
            with pytest.raises(AgentValidationError):
                await create_draft_version_service(
                    session,
                    org_id=ORG_ID,
                    account_id=ACCOUNT_ID,
                    agent_id=agent.id,
                    payload=_version_payload(mcp_servers=bad_mcp),
                )
        for bad_secret in (
            [{"env_var": 123, "secret_key": "secretref://KEY"}],
            [{"env_var": "API_KEY", "secret_key": "\u2022\u2022partial"}],
        ):
            with pytest.raises(AgentValidationError):
                await create_draft_version_service(
                    session,
                    org_id=ORG_ID,
                    account_id=ACCOUNT_ID,
                    agent_id=agent.id,
                    payload=_version_payload(secret_refs=bad_secret),
                )


async def test_chain_edge_cases_model_resolution_and_export_tamper(engine: AsyncEngine, registry: None, monkeypatch: pytest.MonkeyPatch) -> None:
    factory = session_factory(engine)
    async with factory() as session, session.begin():
        agent = await seed_agent(session)
        long_purpose = "x" * 200
        agent.description = long_purpose
        await session.flush()
        root, _ = await create_draft_version_service(
            session,
            org_id=ORG_ID,
            account_id=ACCOUNT_ID,
            agent_id=agent.id,
            payload=_version_payload(),
        )
        await publish_agent_version_service(session, org_id=ORG_ID, account_id=ACCOUNT_ID, agent_id=agent.id, version_id=root.id)
        # Child omits model_class: inherits through the published parent chain.
        child, _ = await create_draft_version_service(
            session,
            org_id=ORG_ID,
            account_id=ACCOUNT_ID,
            agent_id=agent.id,
            payload={
                "parent_version_id": str(root.id),
                "harness": "opencodev1",
                "model_class": None,
                "permissions_json": {"read": "allow"},
                "required_environment_capabilities": ["harness:opencodev1"],
            },
        )
        preview_child = await preview_agent_version_service(session, org_id=ORG_ID, agent_id=agent.id, version_id=child.id)
        assert preview_child.provenance["parent"]["versionId"] == str(root.id)
        await publish_agent_version_service(session, org_id=ORG_ID, account_id=ACCOUNT_ID, agent_id=agent.id, version_id=child.id)
        # Model class resolution failures.
        bad_model, _ = await create_draft_version_service(
            session,
            org_id=ORG_ID,
            account_id=ACCOUNT_ID,
            agent_id=agent.id,
            payload=_version_payload(),
        )
        bad_model.model_class = "Bad Class"
        await session.flush()
        with pytest.raises(AgentValidationError):
            await preview_agent_version_service(session, org_id=ORG_ID, agent_id=agent.id, version_id=bad_model.id)
        bad_model.model_class = "builder"

        def _raise_resolution(_registry: object, _class_name: str, _node_id: str) -> str:
            raise ModelClassResolutionError("model class missing")

        monkeypatch.setattr(agent_version_service, "_model_for_class", _raise_resolution)
        with pytest.raises(AgentValidationError):
            await preview_agent_version_service(session, org_id=ORG_ID, agent_id=agent.id, version_id=bad_model.id)
        monkeypatch.setattr(agent_version_service, "_model_for_class", lambda _r, _c, _n: "gpt-test")
        original_slug = agent.slug
        agent.slug = "Bad Slug"
        await session.flush()
        with pytest.raises(AgentValidationError):
            await preview_agent_version_service(session, org_id=ORG_ID, agent_id=agent.id, version_id=bad_model.id)
        agent.slug = original_slug
        await session.flush()
        # Missing agent/version not-found paths.
        with pytest.raises(AgentNotFoundError):
            await publish_agent_version_service(session, org_id=ORG_ID, account_id=ACCOUNT_ID, agent_id=uuid.uuid4(), version_id=bad_model.id)
        with pytest.raises(AgentNotFoundError):
            await publish_agent_version_service(session, org_id=ORG_ID, account_id=ACCOUNT_ID, agent_id=agent.id, version_id=uuid.uuid4())
        with pytest.raises(AgentNotFoundError):
            await preview_agent_version_service(session, org_id=ORG_ID, agent_id=uuid.uuid4(), version_id=bad_model.id)
        with pytest.raises(AgentNotFoundError):
            await archive_agent_version_service(session, org_id=ORG_ID, account_id=ACCOUNT_ID, agent_id=uuid.uuid4(), version_id=root.id)
        with pytest.raises(AgentNotFoundError):
            await archive_agent_version_service(session, org_id=ORG_ID, account_id=ACCOUNT_ID, agent_id=agent.id, version_id=uuid.uuid4())
        # Draft export refusal and tampered bundle verification.
        with pytest.raises(AgentConflictError):
            await export_agent_version_service(
                session,
                org_id=ORG_ID,
                agent_id=agent.id,
                version_ref=str(bad_model.id),
                export_format="farna",
            )
        stored_root = await get_agent_version(session, root.id, org_id=ORG_ID)
        assert stored_root is not None
        original_bundle = stored_root.bundle_text
        stored_root.bundle_text = "{}"
        await session.flush()
        with pytest.raises(AgentConflictError):
            await export_agent_version_service(
                session,
                org_id=ORG_ID,
                agent_id=agent.id,
                version_ref=str(root.id),
                export_format="farna",
            )
        stored_root.bundle_text = original_bundle
        await session.flush()
        root_export = await export_agent_version_service(
            session,
            org_id=ORG_ID,
            agent_id=agent.id,
            version_ref=str(root.id),
            export_format="farna",
        )
        assert not root_export["snippets"]
        assert not root_export["provenance"]["snippets"]
        # MCP server without a pinned tools_hash is pinned at publish.
        server = await seed_mcp_server(session, tools_hash=TOOLS_HASH)
        unpinned, _ = await create_draft_version_service(
            session,
            org_id=ORG_ID,
            account_id=ACCOUNT_ID,
            agent_id=agent.id,
            payload=_version_payload(mcp_servers=[{"mcp_server_id": str(server.id)}]),
        )
        published_unpinned = await publish_agent_version_service(
            session,
            org_id=ORG_ID,
            account_id=ACCOUNT_ID,
            agent_id=agent.id,
            version_id=unpinned.id,
        )
        assert published_unpinned.status == "published"
        pinned_rows = (await children_for_version(session, org_id=ORG_ID, version_id=unpinned.id)).mcp_servers
        assert pinned_rows[0].tools_hash == TOOLS_HASH
        # Missing snippet version in the chain.
        snippet, snippet_version, _ = await create_snippet_service(
            session,
            org_id=ORG_ID,
            workspace_id=WORKSPACE_ID,
            account_id=ACCOUNT_ID,
            name="Ephemeral",
            slug="ephemeral",
            kind="role",
            folder_id=None,
            body="Body.",
            config_json=None,
            tags=None,
        )
        assert snippet_version is not None
        missing_snippet_draft, _ = await create_draft_version_service(
            session,
            org_id=ORG_ID,
            account_id=ACCOUNT_ID,
            agent_id=agent.id,
            payload=_version_payload(snippets=[{"mode": "include", "target_key": "e", "snippet_version_id": str(snippet_version.id), "ordinal": 0}]),
        )
        await session.delete(snippet_version)
        await session.flush()
        with pytest.raises(AgentValidationError):
            await publish_agent_version_service(
                session,
                org_id=ORG_ID,
                account_id=ACCOUNT_ID,
                agent_id=agent.id,
                version_id=missing_snippet_draft.id,
            )
        # Missing MCP server in the chain (soft-deleted after draft).
        missing_mcp_draft, _ = await create_draft_version_service(
            session,
            org_id=ORG_ID,
            account_id=ACCOUNT_ID,
            agent_id=agent.id,
            payload=_version_payload(mcp_servers=[{"mcp_server_id": str(server.id), "tools_hash": TOOLS_HASH}]),
        )
        from datetime import UTC, datetime

        server.deleted_at = datetime.now(UTC)
        await session.flush()
        with pytest.raises(AgentValidationError):
            await publish_agent_version_service(
                session,
                org_id=ORG_ID,
                account_id=ACCOUNT_ID,
                agent_id=agent.id,
                version_id=missing_mcp_draft.id,
            )
        assert snippet.id is not None


async def test_chain_loader_structural_failures(engine: AsyncEngine, registry: None) -> None:
    factory = session_factory(engine)
    async with factory() as session, session.begin():
        agent = await seed_agent(session)
        root, _ = await create_draft_version_service(session, org_id=ORG_ID, account_id=ACCOUNT_ID, agent_id=agent.id, payload=_version_payload())
        await publish_agent_version_service(session, org_id=ORG_ID, account_id=ACCOUNT_ID, agent_id=agent.id, version_id=root.id)
        cases: list[tuple[str, dict[str, object]]] = []
        # Missing parent.
        missing_parent, _ = await create_draft_version_service(session, org_id=ORG_ID, account_id=ACCOUNT_ID, agent_id=agent.id, payload=_version_payload())
        missing_parent.parent_version_id = uuid.uuid4()
        await session.flush()
        cases.append(("missing", {"version_id": missing_parent.id}))
        # Unpublished parent.
        unpublished_child, _ = await create_draft_version_service(session, org_id=ORG_ID, account_id=ACCOUNT_ID, agent_id=agent.id, payload=_version_payload())
        unpublished_child.parent_version_id = root.id
        await session.flush()
        # We emulate an unpublished parent by flipping the parent's status temporarily.
        root_row = await get_agent_version(session, root.id, org_id=ORG_ID)
        assert root_row is not None
        root_row.status = "draft"
        await session.flush()
        with pytest.raises(AgentValidationError):
            await publish_agent_version_service(session, org_id=ORG_ID, account_id=ACCOUNT_ID, agent_id=agent.id, version_id=unpublished_child.id)
        root_row.status = "published"
        await session.flush()
        # Kind mismatch.
        kind_child, _ = await create_draft_version_service(session, org_id=ORG_ID, account_id=ACCOUNT_ID, agent_id=agent.id, payload=_version_payload())
        kind_child.parent_version_id = root.id
        await session.flush()
        root_row.kind = "inline_llm"
        root_row.harness = None
        await session.flush()
        with pytest.raises(AgentValidationError):
            await publish_agent_version_service(session, org_id=ORG_ID, account_id=ACCOUNT_ID, agent_id=agent.id, version_id=kind_child.id)
        root_row.kind = "harness"
        root_row.harness = "opencodev1"
        kind_child.parent_version_id = None
        await session.flush()
        # Cycle reaching the child through the parent chain.
        cycle_child, _ = await create_draft_version_service(session, org_id=ORG_ID, account_id=ACCOUNT_ID, agent_id=agent.id, payload=_version_payload())
        cycle_child.parent_version_id = root.id
        await session.flush()
        root_row.parent_version_id = cycle_child.id
        await session.flush()
        with pytest.raises(AgentValidationError):
            await publish_agent_version_service(session, org_id=ORG_ID, account_id=ACCOUNT_ID, agent_id=agent.id, version_id=cycle_child.id)
        root_row.parent_version_id = None
        cycle_child.parent_version_id = None
        await session.flush()
        # Parent chain cycle and depth in draft validation.
        cycle_root, _ = await create_draft_version_service(session, org_id=ORG_ID, account_id=ACCOUNT_ID, agent_id=agent.id, payload=_version_payload())
        await publish_agent_version_service(session, org_id=ORG_ID, account_id=ACCOUNT_ID, agent_id=agent.id, version_id=cycle_root.id)
        cycle_child_pub, _ = await create_draft_version_service(
            session,
            org_id=ORG_ID,
            account_id=ACCOUNT_ID,
            agent_id=agent.id,
            payload=_version_payload(parent_version_id=str(cycle_root.id)),
        )
        await publish_agent_version_service(session, org_id=ORG_ID, account_id=ACCOUNT_ID, agent_id=agent.id, version_id=cycle_child_pub.id)
        cycle_root_row = await get_agent_version(session, cycle_root.id, org_id=ORG_ID)
        assert cycle_root_row is not None
        cycle_root_row.parent_version_id = cycle_child_pub.id
        await session.flush()
        with pytest.raises(AgentValidationError):
            await create_draft_version_service(
                session,
                org_id=ORG_ID,
                account_id=ACCOUNT_ID,
                agent_id=agent.id,
                payload=_version_payload(parent_version_id=str(cycle_root.id)),
            )
        cycle_root_row.parent_version_id = None
        await session.flush()
        depth_agent = await seed_agent(session, name="Deep", slug="deep-agent")
        previous_id: uuid.UUID | None = None
        for _ in range(9):
            depth_payload = _version_payload()
            if previous_id is not None:
                depth_payload["parent_version_id"] = str(previous_id)
            depth_version, _ = await create_draft_version_service(
                session,
                org_id=ORG_ID,
                account_id=ACCOUNT_ID,
                agent_id=depth_agent.id,
                payload=depth_payload,
            )
            await publish_agent_version_service(
                session,
                org_id=ORG_ID,
                account_id=ACCOUNT_ID,
                agent_id=depth_agent.id,
                version_id=depth_version.id,
            )
            previous_id = depth_version.id
        with pytest.raises(AgentValidationError):
            await create_draft_version_service(
                session,
                org_id=ORG_ID,
                account_id=ACCOUNT_ID,
                agent_id=depth_agent.id,
                payload=_version_payload(parent_version_id=str(previous_id)),
            )
        cases.clear()


async def test_parent_validation_and_inherited_snippet_targets(engine: AsyncEngine, registry: None) -> None:
    factory = session_factory(engine)
    async with factory() as session, session.begin():
        agent = await seed_agent(session)
        snippet, version, _ = await create_snippet_service(
            session,
            org_id=ORG_ID,
            workspace_id=WORKSPACE_ID,
            account_id=ACCOUNT_ID,
            name="Base",
            slug="base-snippet",
            kind="role",
            folder_id=None,
            body="Base body.",
            config_json=None,
            tags=None,
        )
        assert version is not None
        draft, _ = await create_draft_version_service(
            session,
            org_id=ORG_ID,
            account_id=ACCOUNT_ID,
            agent_id=agent.id,
            payload=_version_payload(
                snippets=[
                    {"mode": "include", "target_key": "a", "snippet_version_id": str(version.id), "ordinal": 0},
                ]
            ),
        )
        with pytest.raises(AgentValidationError):
            await update_draft_version_service(
                session,
                org_id=ORG_ID,
                account_id=ACCOUNT_ID,
                agent_id=agent.id,
                version_id=draft.id,
                payload={"parent_version_id": str(draft.id)},
            )
        # Duplicate ordinals and duplicate override target keys within one version.
        with pytest.raises(AgentValidationError):
            await create_draft_version_service(
                session,
                org_id=ORG_ID,
                account_id=ACCOUNT_ID,
                agent_id=agent.id,
                payload=_version_payload(
                    snippets=[
                        {"mode": "include", "target_key": "one", "snippet_version_id": str(version.id), "ordinal": 0},
                        {"mode": "include", "target_key": "two", "snippet_version_id": str(version.id), "ordinal": 0},
                    ]
                ),
            )
        with pytest.raises(AgentValidationError):
            await create_draft_version_service(
                session,
                org_id=ORG_ID,
                account_id=ACCOUNT_ID,
                agent_id=agent.id,
                payload=_version_payload(
                    snippets=[
                        {"mode": "override", "target_key": "same", "snippet_version_id": str(version.id), "ordinal": 0},
                        {"mode": "override", "target_key": "same", "snippet_version_id": str(version.id), "ordinal": 1},
                    ]
                ),
            )
        with pytest.raises(AgentValidationError):
            await create_draft_version_service(
                session,
                org_id=ORG_ID,
                account_id=ACCOUNT_ID,
                agent_id=agent.id,
                payload=_version_payload(secret_refs=[{"env_var": "API_KEY", "secret_key": 123}]),
            )
        # Parent that is still a draft fails at draft creation.
        with pytest.raises(AgentValidationError):
            await create_draft_version_service(
                session,
                org_id=ORG_ID,
                account_id=ACCOUNT_ID,
                agent_id=agent.id,
                payload=_version_payload(parent_version_id=str(draft.id)),
            )
        await publish_agent_version_service(session, org_id=ORG_ID, account_id=ACCOUNT_ID, agent_id=agent.id, version_id=draft.id)
        # Kind mismatch fails at draft creation when the parent is inline.
        draft_row = await get_agent_version(session, draft.id, org_id=ORG_ID)
        assert draft_row is not None
        draft_row.kind = "inline_llm"
        draft_row.harness = None
        await session.flush()
        with pytest.raises(AgentValidationError):
            await create_draft_version_service(
                session,
                org_id=ORG_ID,
                account_id=ACCOUNT_ID,
                agent_id=agent.id,
                payload=_version_payload(parent_version_id=str(draft.id)),
            )
        draft_row.kind = "harness"
        draft_row.harness = "opencodev1"
        await session.flush()
        # Remove target not present anywhere in the parent chain.
        with pytest.raises(AgentValidationError):
            await create_draft_version_service(
                session,
                org_id=ORG_ID,
                account_id=ACCOUNT_ID,
                agent_id=agent.id,
                payload=_version_payload(
                    parent_version_id=str(draft.id),
                    snippets=[{"mode": "remove", "target_key": "missing", "ordinal": 0}],
                ),
            )
        # Remove target previously removed by the parent returns missing.
        mid, _ = await create_draft_version_service(
            session,
            org_id=ORG_ID,
            account_id=ACCOUNT_ID,
            agent_id=agent.id,
            payload=_version_payload(
                parent_version_id=str(draft.id),
                snippets=[{"mode": "remove", "target_key": "a", "ordinal": 0}],
            ),
        )
        await publish_agent_version_service(session, org_id=ORG_ID, account_id=ACCOUNT_ID, agent_id=agent.id, version_id=mid.id)
        with pytest.raises(AgentValidationError):
            await create_draft_version_service(
                session,
                org_id=ORG_ID,
                account_id=ACCOUNT_ID,
                agent_id=agent.id,
                payload=_version_payload(
                    parent_version_id=str(mid.id),
                    snippets=[{"mode": "remove", "target_key": "a", "ordinal": 0}],
                ),
            )
        assert snippet.id is not None


async def test_chain_loader_missing_parent_and_depth_overflow(engine: AsyncEngine, registry: None) -> None:
    factory = session_factory(engine)
    async with factory() as session, session.begin():
        agent = await seed_agent(session)
        root, _ = await create_draft_version_service(session, org_id=ORG_ID, account_id=ACCOUNT_ID, agent_id=agent.id, payload=_version_payload())
        await publish_agent_version_service(session, org_id=ORG_ID, account_id=ACCOUNT_ID, agent_id=agent.id, version_id=root.id)
        missing_parent, _ = await create_draft_version_service(session, org_id=ORG_ID, account_id=ACCOUNT_ID, agent_id=agent.id, payload=_version_payload())
        missing_parent.parent_version_id = uuid.uuid4()
        await session.flush()
        with pytest.raises(AgentValidationError):
            await publish_agent_version_service(
                session,
                org_id=ORG_ID,
                account_id=ACCOUNT_ID,
                agent_id=agent.id,
                version_id=missing_parent.id,
            )
        # Build a published chain of nine versions, then splice a draft under it to overflow the loader.
        depth_agent = await seed_agent(session, name="Depth", slug="depth-agent")
        previous_id: uuid.UUID | None = None
        versions: list[uuid.UUID] = []
        for _ in range(9):
            depth_payload = _version_payload()
            if previous_id is not None:
                depth_payload["parent_version_id"] = str(previous_id)
            depth_version, _ = await create_draft_version_service(
                session,
                org_id=ORG_ID,
                account_id=ACCOUNT_ID,
                agent_id=depth_agent.id,
                payload=depth_payload,
            )
            await publish_agent_version_service(
                session,
                org_id=ORG_ID,
                account_id=ACCOUNT_ID,
                agent_id=depth_agent.id,
                version_id=depth_version.id,
            )
            versions.append(depth_version.id)
            previous_id = depth_version.id
        spliced, _ = await create_draft_version_service(
            session,
            org_id=ORG_ID,
            account_id=ACCOUNT_ID,
            agent_id=depth_agent.id,
            payload=_version_payload(parent_version_id=str(versions[-2])),
        )
        spliced.parent_version_id = versions[-1]
        await session.flush()
        with pytest.raises(AgentValidationError):
            await publish_agent_version_service(
                session,
                org_id=ORG_ID,
                account_id=ACCOUNT_ID,
                agent_id=depth_agent.id,
                version_id=spliced.id,
            )


async def test_extra_branch_paths(engine: AsyncEngine, registry: None) -> None:
    factory = session_factory(engine)
    async with factory() as session, session.begin():
        agent = await seed_agent(session)
        created = await crud_create_snippet(session, org_id=ORG_ID, workspace_id=WORKSPACE_ID, name="NoBody", slug="no-body", kind="role")
        updated = await crud_update_snippet(session, created.id, {"folder_id": None}, org_id=ORG_ID)
        assert updated is not None
        assert mask_resolution_json({"secretRefs": "not-a-list"}) == {"secretRefs": "not-a-list"}
        assert mask_resolution_json({"secretRefs": ["not-a-dict"]}) == {"secretRefs": ["not-a-dict"]}
        assert mask_resolution_json({"secretRefs": [{"purpose": "x"}]}) == {"secretRefs": [{"purpose": "x"}]}
        assert mask_resolution_json({"secretRefs": [{"vaultKey": "k"}]})["secretRefs"][0]["vaultKey"] == "\u2022" * 6
        assert mask_resolution_json({"secretRefs": [{"reference": "r"}]})["secretRefs"][0]["reference"] == "\u2022" * 6
        root, _ = await create_draft_version_service(session, org_id=ORG_ID, account_id=ACCOUNT_ID, agent_id=agent.id, payload=_version_payload())
        await publish_agent_version_service(session, org_id=ORG_ID, account_id=ACCOUNT_ID, agent_id=agent.id, version_id=root.id)
        middle, _ = await create_draft_version_service(
            session,
            org_id=ORG_ID,
            account_id=ACCOUNT_ID,
            agent_id=agent.id,
            payload={
                "parent_version_id": str(root.id),
                "harness": "opencodev1",
                "permissions_json": {"read": "allow"},
                "required_environment_capabilities": ["harness:opencodev1"],
            },
        )
        await publish_agent_version_service(session, org_id=ORG_ID, account_id=ACCOUNT_ID, agent_id=agent.id, version_id=middle.id)
        leaf, _ = await create_draft_version_service(
            session,
            org_id=ORG_ID,
            account_id=ACCOUNT_ID,
            agent_id=agent.id,
            payload={
                "parent_version_id": str(middle.id),
                "harness": "opencodev1",
                "permissions_json": {"read": "allow"},
                "required_environment_capabilities": ["harness:opencodev1"],
            },
        )
        published_leaf = await publish_agent_version_service(
            session,
            org_id=ORG_ID,
            account_id=ACCOUNT_ID,
            agent_id=agent.id,
            version_id=leaf.id,
        )
        assert published_leaf.status == "published"
        archive_agent = await seed_agent(session, name="Archive", slug="archive-agent")
        first, _ = await create_draft_version_service(session, org_id=ORG_ID, account_id=ACCOUNT_ID, agent_id=archive_agent.id, payload=_version_payload())
        await publish_agent_version_service(session, org_id=ORG_ID, account_id=ACCOUNT_ID, agent_id=archive_agent.id, version_id=first.id)
        second, _ = await create_draft_version_service(session, org_id=ORG_ID, account_id=ACCOUNT_ID, agent_id=archive_agent.id, payload=_version_payload())
        await publish_agent_version_service(session, org_id=ORG_ID, account_id=ACCOUNT_ID, agent_id=archive_agent.id, version_id=second.id)
        archived_old = await archive_agent_version_service(
            session,
            org_id=ORG_ID,
            account_id=ACCOUNT_ID,
            agent_id=archive_agent.id,
            version_id=first.id,
        )
        assert archived_old.status == "archived"
        assert archive_agent.current_version_id == second.id


async def test_child_inherits_harness_and_model_class_on_publish(engine: AsyncEngine, registry: None) -> None:
    factory = session_factory(engine)
    async with factory() as session, session.begin():
        agent = await seed_agent(session)
        root, _ = await create_draft_version_service(
            session,
            org_id=ORG_ID,
            account_id=ACCOUNT_ID,
            agent_id=agent.id,
            payload=_version_payload(),
        )
        await publish_agent_version_service(
            session,
            org_id=ORG_ID,
            account_id=ACCOUNT_ID,
            agent_id=agent.id,
            version_id=root.id,
        )
        child, _ = await create_draft_version_service(
            session,
            org_id=ORG_ID,
            account_id=ACCOUNT_ID,
            agent_id=agent.id,
            payload={
                "parent_version_id": str(root.id),
                "permissions_json": {"read": "allow"},
                "required_environment_capabilities": ["harness:opencodev1"],
            },
        )
        assert child.harness is None
        assert child.model_class is None
        published = await publish_agent_version_service(
            session,
            org_id=ORG_ID,
            account_id=ACCOUNT_ID,
            agent_id=agent.id,
            version_id=child.id,
        )
        assert published.status == "published"
        assert published.harness == "opencodev1"
        assert published.model_class == "builder"


async def test_remove_modes_for_files_mcp_and_secret_refs(engine: AsyncEngine, registry: None) -> None:
    factory = session_factory(engine)
    async with factory() as session, session.begin():
        agent = await seed_agent(session)
        server = await seed_mcp_server(session, tools_hash=TOOLS_HASH)
        await seed_secret(session, "OPENAI_KEY")
        parent, _ = await create_draft_version_service(
            session,
            org_id=ORG_ID,
            account_id=ACCOUNT_ID,
            agent_id=agent.id,
            payload=_version_payload(
                files=[{"path": "skill/review/SKILL.md", "content": "---\nkind: skill\nid: review\ndescription: Reviews\n---\n\nBody.\n"}],
                mcp_servers=[{"mcp_server_id": str(server.id), "tools_hash": TOOLS_HASH}],
                secret_refs=[{"env_var": "OPENAI_API_KEY", "secret_key": "secretref://OPENAI_KEY"}],
            ),
        )
        await publish_agent_version_service(
            session,
            org_id=ORG_ID,
            account_id=ACCOUNT_ID,
            agent_id=agent.id,
            version_id=parent.id,
        )
        child, children = await create_draft_version_service(
            session,
            org_id=ORG_ID,
            account_id=ACCOUNT_ID,
            agent_id=agent.id,
            payload=_version_payload(
                parent_version_id=str(parent.id),
                files=[{"path": "skill/review/SKILL.md", "mode": "remove"}],
                mcp_servers=[{"mcp_server_id": str(server.id), "mode": "remove"}],
                secret_refs=[{"env_var": "OPENAI_API_KEY", "mode": "remove"}],
            ),
        )
        assert children.files[0].mode == "remove"
        assert children.files[0].content is None
        assert children.files[0].sha256 is None
        assert children.mcp_servers[0].mode == "remove"
        assert children.secret_refs[0].mode == "remove"
        assert children.secret_refs[0].secret_key is None
        preview = await preview_agent_version_service(session, org_id=ORG_ID, agent_id=agent.id, version_id=child.id)
        assert not preview.resolved_json["files"]
        assert not preview.resolved_json["mcpServers"]
        assert not preview.resolved_json["secretRefs"]
        published = await publish_agent_version_service(
            session,
            org_id=ORG_ID,
            account_id=ACCOUNT_ID,
            agent_id=agent.id,
            version_id=child.id,
        )
        assert published.status == "published"
        mcp_unbound = await audit_events_for(session, event_type="agent_mcp_unbound")
        secret_unbound = await audit_events_for(session, event_type="agent_secret_ref_unbound")
        assert len(mcp_unbound) == 1
        assert mcp_unbound[0].payload_json["mcp_server_ids"] == [str(server.id)]
        assert len(secret_unbound) == 1
        assert secret_unbound[0].payload_json["env_vars"] == ["OPENAI_API_KEY"]
        assert preview.resolved_json["harness"] == "opencodev1"


async def test_update_draft_emits_unbound_and_additions_only(engine: AsyncEngine, registry: None) -> None:
    factory = session_factory(engine)
    async with factory() as session, session.begin():
        agent = await seed_agent(session)
        server = await seed_mcp_server(session, tools_hash=TOOLS_HASH)
        await seed_secret(session, "OPENAI_KEY")
        draft, _ = await create_draft_version_service(
            session,
            org_id=ORG_ID,
            account_id=ACCOUNT_ID,
            agent_id=agent.id,
            payload=_version_payload(
                mcp_servers=[{"mcp_server_id": str(server.id), "tools_hash": TOOLS_HASH}],
                secret_refs=[{"env_var": "OPENAI_API_KEY", "secret_key": "secretref://OPENAI_KEY"}],
            ),
        )
        assert len(await audit_events_for(session, event_type="agent_mcp_bound")) == 1
        assert len(await audit_events_for(session, event_type="agent_secret_ref_bound")) == 1
        await update_draft_version_service(
            session,
            org_id=ORG_ID,
            account_id=ACCOUNT_ID,
            agent_id=agent.id,
            version_id=draft.id,
            payload={
                "mcp_servers": [{"mcp_server_id": str(server.id), "tools_hash": TOOLS_HASH}],
                "secret_refs": [{"env_var": "OPENAI_API_KEY", "secret_key": "\u2022" * 6}],
            },
        )
        assert len(await audit_events_for(session, event_type="agent_mcp_bound")) == 1
        assert len(await audit_events_for(session, event_type="agent_secret_ref_bound")) == 1
        await update_draft_version_service(
            session,
            org_id=ORG_ID,
            account_id=ACCOUNT_ID,
            agent_id=agent.id,
            version_id=draft.id,
            payload={"mcp_servers": [], "secret_refs": []},
        )
        assert len(await audit_events_for(session, event_type="agent_mcp_unbound")) == 1
        assert len(await audit_events_for(session, event_type="agent_secret_ref_unbound")) == 1
        assert len(await audit_events_for(session, event_type="agent_mcp_bound")) == 1
        assert len(await audit_events_for(session, event_type="agent_secret_ref_bound")) == 1
        await update_draft_version_service(
            session,
            org_id=ORG_ID,
            account_id=ACCOUNT_ID,
            agent_id=agent.id,
            version_id=draft.id,
            payload={
                "mcp_servers": [{"mcp_server_id": str(server.id), "tools_hash": TOOLS_HASH}],
                "secret_refs": [{"env_var": "OPENAI_API_KEY", "secret_key": "secretref://OPENAI_KEY"}],
            },
        )
        assert len(await audit_events_for(session, event_type="agent_mcp_bound")) == 2
        assert len(await audit_events_for(session, event_type="agent_secret_ref_bound")) == 2


async def test_remove_mode_validation_errors(engine: AsyncEngine, registry: None) -> None:
    factory = session_factory(engine)
    async with factory() as session, session.begin():
        agent = await seed_agent(session)
        server = await seed_mcp_server(session, tools_hash=TOOLS_HASH)
        with pytest.raises(AgentValidationError):
            await create_draft_version_service(
                session,
                org_id=ORG_ID,
                account_id=ACCOUNT_ID,
                agent_id=agent.id,
                payload=_version_payload(files=[{"path": "command/run.md", "mode": "bogus", "content": "x"}]),
            )
        with pytest.raises(AgentValidationError):
            await create_draft_version_service(
                session,
                org_id=ORG_ID,
                account_id=ACCOUNT_ID,
                agent_id=agent.id,
                payload=_version_payload(mcp_servers=[{"mcp_server_id": str(server.id), "mode": "bogus"}]),
            )
        with pytest.raises(AgentValidationError):
            await create_draft_version_service(
                session,
                org_id=ORG_ID,
                account_id=ACCOUNT_ID,
                agent_id=agent.id,
                payload=_version_payload(secret_refs=[{"env_var": "API_KEY", "mode": "bogus", "secret_key": "secretref://KEY"}]),
            )


async def test_internal_source_argument_rejects_unknown_value(engine: AsyncEngine, registry: None) -> None:
    factory = session_factory(engine)
    async with factory() as session, session.begin():
        agent = await seed_agent(session)
        with pytest.raises(AgentValidationError):
            await create_draft_version_service(
                session,
                org_id=ORG_ID,
                account_id=ACCOUNT_ID,
                agent_id=agent.id,
                payload=_version_payload(),
                source="bogus",
            )


async def test_list_agents_by_kind_offset_page_and_missing_parent(engine: AsyncEngine, registry: None) -> None:
    from farna.core.agent_version_service import _effective_model_class, _inherited_snippet_version_id
    from farna.db.crud.agent_query import list_agents_by_kind
    from farna.db.models.agent_version import AgentVersion

    factory = session_factory(engine)
    async with factory() as session, session.begin():
        await seed_agent(session, name="P1", slug="p1")
        await seed_agent(session, name="P2", slug="p2")
        await seed_agent(session, name="P3", slug="p3")
        page2 = await list_agents_by_kind(session, org_id=ORG_ID, kind="harness", page=2, page_size=1)
        assert page2.total == 3
        assert len(page2.items) == 1
        assert (
            await _inherited_snippet_version_id(
                session,
                org_id=ORG_ID,
                parent_version_id=uuid.uuid4(),
                target_key="role",
            )
            is None
        )
        orphan = AgentVersion(
            id=uuid.uuid4(),
            organisation_id=ORG_ID,
            agent_id=uuid.uuid4(),
            version_no=1,
            status="draft",
            kind="harness",
            parent_version_id=uuid.uuid4(),
            required_environment_capabilities=[],
            permissions_json={},
        )
        with pytest.raises(AgentValidationError):
            _effective_model_class(orphan, {})


async def test_list_agents_by_kind_combines_kind_and_catalogue_only(engine: AsyncEngine, registry: None) -> None:
    from farna.db.crud.agent_query import list_agents_by_kind

    factory = session_factory(engine)
    async with factory() as session, session.begin():
        catalogue_harness = await seed_agent(session, name="Catalogue Harness", slug="catalogue-harness", kind="harness")
        catalogue_harness.catalogue_source = {"identifier": "bundle-harness", "version": "1.0.0", "digest": HASH_A}
        plain_harness = await seed_agent(session, name="Plain Harness", slug="plain-harness", kind="harness")
        catalogue_inline = await seed_agent(session, name="Catalogue Inline", slug="catalogue-inline", kind="inline_llm")
        catalogue_inline.catalogue_source = {"identifier": "bundle-inline", "version": "1.0.0", "digest": HASH_A}
        await session.flush()
        combined = await list_agents_by_kind(session, org_id=ORG_ID, kind="harness", catalogue_only=True)
        assert {item.id for item in combined.items} == {catalogue_harness.id}
        harness_only = await list_agents_by_kind(session, org_id=ORG_ID, kind="harness")
        assert {item.id for item in harness_only.items} == {catalogue_harness.id, plain_harness.id}
        catalogue_only = await list_agents_by_kind(session, org_id=ORG_ID, kind=None, catalogue_only=True)
        assert {item.id for item in catalogue_only.items} == {catalogue_harness.id, catalogue_inline.id}
        page_two = await list_agents_by_kind(session, org_id=ORG_ID, kind="harness", catalogue_only=True, page=2, page_size=1)
        assert page_two.total == 1
        assert not page_two.items


async def test_malformed_child_collections_raise_validation_errors(engine: AsyncEngine, registry: None) -> None:
    factory = session_factory(engine)
    async with factory() as session, session.begin():
        agent = await seed_agent(session)
        bad_payloads = [
            _version_payload(files="not-a-list"),
            _version_payload(files=["not-an-object"]),
            _version_payload(mcp_servers={"mcp_server_id": str(uuid.uuid4())}),
            _version_payload(secret_refs=[[]]),
            _version_payload(snippets=[None]),
            _version_payload(snippets=[{"mode": "include", "target_key": "x", "snippet_version_id": "bad-uuid", "ordinal": 0}]),
        ]
        for payload in bad_payloads:
            with pytest.raises(AgentValidationError):
                await create_draft_version_service(
                    session,
                    org_id=ORG_ID,
                    account_id=ACCOUNT_ID,
                    agent_id=agent.id,
                    payload=payload,
                )
        draft, _ = await create_draft_version_service(
            session,
            org_id=ORG_ID,
            account_id=ACCOUNT_ID,
            agent_id=agent.id,
            payload=_version_payload(),
        )
        for payload in bad_payloads:
            with pytest.raises(AgentValidationError):
                await update_draft_version_service(
                    session,
                    org_id=ORG_ID,
                    account_id=ACCOUNT_ID,
                    agent_id=agent.id,
                    version_id=draft.id,
                    payload=payload,
                )


def test_resolved_snippet_version_ids_handles_malformed_and_deduplicates() -> None:
    from farna.core.agent_version_service import _resolved_snippet_version_ids

    snippet_version_id = uuid.uuid4()
    assert _resolved_snippet_version_ids(None) is None
    assert _resolved_snippet_version_ids({}) is None
    assert _resolved_snippet_version_ids({"roleSnippets": "not-a-list", "guidanceSnippets": []}) is None
    assert _resolved_snippet_version_ids(
        {
            "roleSnippets": [],
            "guidanceSnippets": [
                None,
                {"snippetVersionId": None},
                {"snippetVersionId": "not-a-uuid"},
                {"snippetVersionId": str(snippet_version_id)},
                {"snippetVersionId": str(snippet_version_id)},
            ],
        }
    ) == [snippet_version_id]


async def test_secret_use_gate_only_when_secret_refs_are_written(engine: AsyncEngine, registry: None) -> None:
    from farna.core.secret_use import SecretUseDenied

    no_secret_use = SecretUseActor(
        organisation_id=ORG_ID,
        account_id=ACCOUNT_ID,
        org_role="operator",
        key_grants=frozenset({"agent.update"}),
    )
    factory = session_factory(engine)
    async with factory() as session, session.begin():
        agent = await seed_agent(session)
        await seed_secret(session, "OPENAI_KEY")
        empty_draft, empty_children = await create_draft_version_service(
            session,
            org_id=ORG_ID,
            account_id=ACCOUNT_ID,
            agent_id=agent.id,
            payload=_version_payload(secret_refs=[]),
        )
        assert not empty_children.secret_refs
        updated, _ = await update_draft_version_service(
            session,
            org_id=ORG_ID,
            account_id=ACCOUNT_ID,
            agent_id=agent.id,
            version_id=empty_draft.id,
            payload={"secret_refs": []},
        )
        assert updated.id == empty_draft.id

        with pytest.raises(SecretUseDenied) as created_denied:
            await create_draft_version_service(
                session,
                org_id=ORG_ID,
                account_id=ACCOUNT_ID,
                agent_id=agent.id,
                payload=_version_payload(secret_refs=[{"env_var": "OPENAI_API_KEY", "secret_key": "secretref://OPENAI_KEY"}]),
                secret_use_actor=no_secret_use,
            )
        assert created_denied.value.reason == "new_resource_requires_secret_use"
        assert "secret_use_required" in created_denied.value.detail

        await update_draft_version_service(
            session,
            org_id=ORG_ID,
            account_id=ACCOUNT_ID,
            agent_id=agent.id,
            version_id=empty_draft.id,
            payload={"secret_refs": [{"env_var": "OPENAI_API_KEY", "secret_key": "secretref://OPENAI_KEY"}]},
        )
        with pytest.raises(SecretUseDenied) as cleared_denied:
            await update_draft_version_service(
                session,
                org_id=ORG_ID,
                account_id=ACCOUNT_ID,
                agent_id=agent.id,
                version_id=empty_draft.id,
                payload={"secret_refs": []},
                secret_use_actor=no_secret_use,
            )
        assert cleared_denied.value.reason == "clearing_requires_secret_use"
        assert "secret_use_required" in cleared_denied.value.detail

        await update_draft_version_service(
            session,
            org_id=ORG_ID,
            account_id=ACCOUNT_ID,
            agent_id=agent.id,
            version_id=empty_draft.id,
            payload={
                "secret_refs": [
                    {"env_var": "OPENAI_API_KEY", "secret_key": "secretref://OPENAI_KEY"},
                    {"env_var": "OTHER_KEY", "secret_key": "secretref://OTHER_KEY"},
                ]
            },
        )
        with pytest.raises(SecretUseDenied) as narrowed_denied:
            await update_draft_version_service(
                session,
                org_id=ORG_ID,
                account_id=ACCOUNT_ID,
                agent_id=agent.id,
                version_id=empty_draft.id,
                payload={"secret_refs": [{"env_var": "OTHER_KEY", "secret_key": "secretref://OTHER_KEY"}]},
                secret_use_actor=no_secret_use,
            )
        assert narrowed_denied.value.reason == "clearing_requires_secret_use"


async def test_snippet_folder_workspace_guards(engine: AsyncEngine) -> None:
    from tests.unit.api.farna_agents_db import seed_workspace

    factory = session_factory(engine)
    async with factory() as session, session.begin():
        other_workspace = await seed_workspace(session, name="Second")
        first_folder = await create_folder_service(session, org_id=ORG_ID, workspace_id=WORKSPACE_ID, account_id=ACCOUNT_ID, name="Docs", parent_id=None)
        second_folder = await create_folder_service(session, org_id=ORG_ID, workspace_id=other_workspace.id, account_id=ACCOUNT_ID, name="Docs", parent_id=None)
        with pytest.raises(AgentValidationError, match="different workspace"):
            await create_folder_service(session, org_id=ORG_ID, workspace_id=WORKSPACE_ID, account_id=ACCOUNT_ID, name="Child", parent_id=second_folder.id)
        with pytest.raises(AgentValidationError, match="different workspace"):
            await update_folder_service(session, org_id=ORG_ID, account_id=ACCOUNT_ID, folder_id=first_folder.id, updates={"parent_id": second_folder.id})
        with pytest.raises(AgentValidationError, match="different workspace"):
            await update_snippet_service(
                session,
                org_id=ORG_ID,
                account_id=ACCOUNT_ID,
                snippet=Snippet(id=uuid.uuid4(), organisation_id=ORG_ID, workspace_id=WORKSPACE_ID, name="Role", slug="role", kind="role", visibility="org"),
                updates={"folder_id": second_folder.id},
            )
        with pytest.raises(AgentValidationError, match="different workspace"):
            await create_snippet_service(
                session,
                org_id=ORG_ID,
                workspace_id=WORKSPACE_ID,
                account_id=ACCOUNT_ID,
                name="Role",
                slug="role-in-other-folder",
                kind="role",
                folder_id=second_folder.id,
                body="Body.",
                config_json=None,
                tags=None,
            )
        listed = await list_snippet_folders(session, org_id=ORG_ID, workspace_id=other_workspace.id)
        assert [folder.id for folder in listed] == [second_folder.id]
