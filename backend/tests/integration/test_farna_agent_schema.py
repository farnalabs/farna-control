"""FAR-3513 - real-Postgres coverage for Farna Agents schema guards.

Proves the migration's RLS org isolation, same-organisation composite FKs,
partial/expression unique indexes and immutability triggers against the migrated
testcontainer.  The trigger and constraint tests run on the superuser engine so
they exercise the database rules directly; the RLS tests run as the
non-superuser role where row-level security actually applies.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

pytestmark = pytest.mark.integration

_NEW_TABLES = (
    "snippet_folders",
    "snippets",
    "snippet_versions",
    "tags",
    "snippet_tags",
    "agent_versions",
    "agent_version_snippets",
    "agent_version_files",
    "agent_version_mcp_servers",
    "agent_version_secret_refs",
)


async def _org(conn: AsyncConnection, label: str) -> uuid.UUID:
    org_id = uuid.uuid4()
    await conn.execute(
        text("INSERT INTO organisations (id, name, slug, settings_json) VALUES (:id, :name, :slug, '{}'::json)"),
        {"id": str(org_id), "name": f"{label} {org_id.hex[:8]}", "slug": f"{label}-{org_id.hex[:8]}"},
    )
    return org_id


async def _account(conn: AsyncConnection) -> uuid.UUID:
    account_id = uuid.uuid4()
    await conn.execute(
        text("INSERT INTO accounts (id, email, display_name, password_hash, auth_provider, active) VALUES (:id, :email, 'User', 'hash', 'local', true)"),
        {"id": str(account_id), "email": f"user-{account_id.hex[:8]}@example.com"},
    )
    return account_id


async def _agent(conn: AsyncConnection, org_id: uuid.UUID, account_id: uuid.UUID, slug: str | None = None) -> uuid.UUID:
    agent_id = uuid.uuid4()
    await conn.execute(
        text(
            "INSERT INTO agents (id, organisation_id, account_id, name, prompt_template, is_executable, prompt_always_visible, prompt_version_history, connector_type_refs, required_environment_capabilities, retry_policy, slug, workspace_id) VALUES (:id, :oid, :aid, :name, 'prompt', true, false, '[]'::jsonb, '[]'::jsonb, '[]'::jsonb, '{}'::jsonb, :slug, test_default_workspace(:oid))"  # noqa: E501
        ),
        {"id": str(agent_id), "oid": str(org_id), "aid": str(account_id), "name": f"Agent {agent_id.hex[:6]}", "slug": slug},
    )
    return agent_id


async def _snippet(conn: AsyncConnection, org_id: uuid.UUID, slug: str, *, deleted: bool = False) -> uuid.UUID:
    snippet_id = uuid.uuid4()
    await conn.execute(
        text("INSERT INTO snippets (id, organisation_id, name, slug, kind, deleted_at, workspace_id) VALUES (:id, :oid, :name, :slug, 'guidance', CASE WHEN :deleted THEN CURRENT_TIMESTAMP ELSE NULL END, test_default_workspace(:oid))"),
        {"id": str(snippet_id), "oid": str(org_id), "name": f"Snippet {snippet_id.hex[:6]}", "slug": slug, "deleted": deleted},
    )
    return snippet_id


async def _snippet_version(
    conn: AsyncConnection,
    org_id: uuid.UUID,
    snippet_id: uuid.UUID,
    version_no: int = 1,
    created_by: uuid.UUID | None = None,
) -> uuid.UUID:
    version_id = uuid.uuid4()
    await conn.execute(
        text("INSERT INTO snippet_versions (id, organisation_id, snippet_id, version_no, body, body_sha256, created_by) VALUES (:id, :oid, :sid, :version_no, 'body', :sha, :created_by)"),
        {
            "id": str(version_id),
            "oid": str(org_id),
            "sid": str(snippet_id),
            "version_no": version_no,
            "sha": "a" * 64,
            "created_by": None if created_by is None else str(created_by),
        },
    )
    return version_id


async def _model_backend(conn: AsyncConnection, org_id: uuid.UUID, account_id: uuid.UUID) -> uuid.UUID:
    backend_id = uuid.uuid4()
    await conn.execute(
        text("INSERT INTO model_backends (id, organisation_id, account_id, name, display_name, provider, model_id, credentials_ciphertext, default_params, workspace_id) VALUES (:id, :oid, :aid, :name, 'Display', 'openai', 'gpt', :cipher, '{}'::jsonb, test_default_workspace(:oid))"),
        {
            "id": str(backend_id),
            "oid": str(org_id),
            "aid": str(account_id),
            "name": f"backend-{backend_id.hex[:6]}",
            "cipher": b"cipher",
        },
    )
    return backend_id


async def _parameter_schema(conn: AsyncConnection, org_id: uuid.UUID, account_id: uuid.UUID) -> uuid.UUID:
    schema_id = uuid.uuid4()
    await conn.execute(
        text("INSERT INTO parameter_schemas (id, organisation_id, workspace_id, account_id, name, version, parameters) VALUES (:id, :oid, test_default_workspace(:oid), :aid, :name, 1, '[]'::jsonb)"),
        {"id": str(schema_id), "oid": str(org_id), "aid": str(account_id), "name": f"schema-{schema_id.hex[:6]}"},
    )
    return schema_id


async def _mcp_server(conn: AsyncConnection, org_id: uuid.UUID) -> uuid.UUID:
    server_id = uuid.uuid4()
    await conn.execute(
        text("INSERT INTO mcp_servers (id, organisation_id, workspace_id, name, transport, endpoint, declared_scopes, tools_json, approval_status, visibility) VALUES (:id, :oid, test_default_workspace(:oid), :name, 'http', 'https://example.com/mcp', '[]'::jsonb, '[]'::jsonb, 'approved', 'org')"),
        {"id": str(server_id), "oid": str(org_id), "name": f"Server {server_id.hex[:6]}"},
    )
    return server_id


async def _schema_version(conn: AsyncConnection, org_id: uuid.UUID, account_id: uuid.UUID) -> tuple[uuid.UUID, str]:
    schema_id = uuid.uuid4()
    version = "1"
    await conn.execute(
        text("INSERT INTO schemas (id, organisation_id, account_id, name, workspace_id) VALUES (:id, :oid, :aid, :name, test_default_workspace(:oid))"),
        {"id": str(schema_id), "oid": str(org_id), "aid": str(account_id), "name": f"jsonschema-{schema_id.hex[:6]}"},
    )
    await conn.execute(
        text("INSERT INTO schema_versions (id, organisation_id, schema_id, version, version_number, definition_json, account_id) VALUES (:id, :oid, :sid, :version, 1, '{}'::jsonb, :aid)"),
        {"id": str(uuid.uuid4()), "oid": str(org_id), "sid": str(schema_id), "version": version, "aid": str(account_id)},
    )
    return schema_id, version


async def _agent_version(
    conn: AsyncConnection,
    org_id: uuid.UUID,
    agent_id: uuid.UUID,
    version_no: int = 1,
    *,
    status: str = "draft",
    created_by: uuid.UUID | None = None,
    published_by: uuid.UUID | None = None,
) -> uuid.UUID:
    version_id = uuid.uuid4()
    published = status != "draft"
    await conn.execute(
        text(
            "INSERT INTO agent_versions (id, organisation_id, agent_id, version_no, status, kind, source, "
            "created_by, published_by, required_environment_capabilities, permissions_json, resolved_json, resolved_digest, bundle_text, bundle_digest, published_at) "
            "VALUES (:id, :oid, :aid, :version_no, :status, 'inline_llm', 'authored', "
            ":created_by, :published_by, '[]'::jsonb, '{}'::jsonb, "
            "CASE WHEN :published THEN '{}'::jsonb ELSE NULL END, "
            "CASE WHEN :published THEN :resolved_digest ELSE NULL END, "
            "CASE WHEN :published THEN '{}' ELSE NULL END, "
            "CASE WHEN :published THEN :bundle_digest ELSE NULL END, "
            "CASE WHEN :published THEN CURRENT_TIMESTAMP ELSE NULL END)"
        ),
        {
            "id": str(version_id),
            "oid": str(org_id),
            "aid": str(agent_id),
            "version_no": version_no,
            "status": status,
            "created_by": None if created_by is None else str(created_by),
            "published_by": None if published_by is None else str(published_by),
            "published": published,
            "resolved_digest": "b" * 64,
            "bundle_digest": "c" * 64,
        },
    )
    return version_id


@asynccontextmanager
async def _two_orgs(db_engine: AsyncEngine) -> AsyncIterator[tuple[uuid.UUID, uuid.UUID, uuid.UUID]]:
    async with db_engine.begin() as conn:
        org_a = await _org(conn, "org-a")
        org_b = await _org(conn, "org-b")
        account_id = await _account(conn)
    yield org_a, org_b, account_id


async def test_cross_org_composite_fk_rejects_foreign_snippet_version(db_engine: AsyncEngine) -> None:
    async with _two_orgs(db_engine) as (org_a, org_b, account_id):
        async with db_engine.begin() as conn:
            agent_a = await _agent(conn, org_a, account_id, "agent-a")
            version_a = await _agent_version(conn, org_a, agent_a)
            snippet_b = await _snippet(conn, org_b, "snippet-b")
            snippet_version_b = await _snippet_version(conn, org_b, snippet_b)
        with pytest.raises(IntegrityError):
            async with db_engine.begin() as conn:
                await conn.execute(
                    text("INSERT INTO agent_version_snippets (id, organisation_id, agent_version_id, snippet_version_id, mode, target_key, ordinal) VALUES (:id, :oid, :vid, :svid, 'include', 'role.a', 0)"),
                    {"id": str(uuid.uuid4()), "oid": str(org_a), "vid": str(version_a), "svid": str(snippet_version_b)},
                )


async def test_cross_org_composite_fk_rejects_foreign_agent(db_engine: AsyncEngine) -> None:
    async with _two_orgs(db_engine) as (org_a, org_b, account_id):
        async with db_engine.begin() as conn:
            agent_b = await _agent(conn, org_b, account_id, "agent-b")
        with pytest.raises(IntegrityError):
            async with db_engine.begin() as conn:
                await _agent_version(conn, org_a, agent_b)


async def test_cross_org_composite_fk_rejects_foreign_mcp_server(db_engine: AsyncEngine) -> None:
    async with _two_orgs(db_engine) as (org_a, org_b, account_id):
        server_b = uuid.uuid4()
        async with db_engine.begin() as conn:
            agent_a = await _agent(conn, org_a, account_id, "agent-a")
            version_a = await _agent_version(conn, org_a, agent_a)
            await conn.execute(
                text(
                    "INSERT INTO mcp_servers (id, organisation_id, workspace_id, name, transport, endpoint, declared_scopes, tools_json, approval_status, visibility) "
                    "VALUES (:id, :oid, test_default_workspace(:oid), 'Server B', 'http', 'https://example.com/mcp', '[]'::jsonb, '[]'::jsonb, 'approved', 'org')"
                ),
                {"id": str(server_b), "oid": str(org_b)},
            )
        with pytest.raises(IntegrityError):
            async with db_engine.begin() as conn:
                await conn.execute(
                    text("INSERT INTO agent_version_mcp_servers (id, organisation_id, agent_version_id, mcp_server_id) VALUES (:id, :oid, :vid, :sid)"),
                    {"id": str(uuid.uuid4()), "oid": str(org_a), "vid": str(version_a), "sid": str(server_b)},
                )


async def test_agent_version_draft_editable_and_published_immutable(db_engine: AsyncEngine) -> None:
    async with _two_orgs(db_engine) as (org_a, _org_b, account_id):
        async with db_engine.begin() as conn:
            agent_id = await _agent(conn, org_a, account_id, "agent-a")
            draft_id = await _agent_version(conn, org_a, agent_id, 1)
            await conn.execute(
                text("UPDATE agent_versions SET prompt_template = 'draft edit' WHERE id = :id"),
                {"id": str(draft_id)},
            )
            await conn.execute(
                text("UPDATE agent_versions SET status = 'published', resolved_json = '{}'::jsonb, resolved_digest = :rd, bundle_text = '{}', bundle_digest = :bd, published_at = CURRENT_TIMESTAMP WHERE id = :id"),
                {"id": str(draft_id), "rd": "b" * 64, "bd": "c" * 64},
            )
        with pytest.raises(DBAPIError):
            async with db_engine.begin() as conn:
                await conn.execute(
                    text("UPDATE agent_versions SET prompt_template = 'tamper' WHERE id = :id"),
                    {"id": str(draft_id)},
                )
        async with db_engine.begin() as conn:
            await conn.execute(
                text("UPDATE agent_versions SET status = 'archived' WHERE id = :id"),
                {"id": str(draft_id)},
            )
        with pytest.raises(DBAPIError):
            async with db_engine.begin() as conn:
                await conn.execute(
                    text("UPDATE agent_versions SET status = 'published' WHERE id = :id"),
                    {"id": str(draft_id)},
                )
        with pytest.raises(DBAPIError):
            async with db_engine.begin() as conn:
                await conn.execute(text("DELETE FROM agent_versions WHERE id = :id"), {"id": str(draft_id)})


async def test_published_agent_version_rejects_content_change_with_archive_transition(db_engine: AsyncEngine) -> None:
    async with _two_orgs(db_engine) as (org_a, _org_b, account_id):
        async with db_engine.begin() as conn:
            agent_id = await _agent(conn, org_a, account_id, "agent-a")
            version_id = await _agent_version(conn, org_a, agent_id, 1, status="published")
        with pytest.raises(DBAPIError):
            async with db_engine.begin() as conn:
                await conn.execute(
                    text("UPDATE agent_versions SET status = 'archived', prompt_template = 'changed' WHERE id = :id"),
                    {"id": str(version_id)},
                )


async def test_draft_agent_version_can_be_deleted(db_engine: AsyncEngine) -> None:
    async with _two_orgs(db_engine) as (org_a, _org_b, account_id):
        async with db_engine.begin() as conn:
            agent_id = await _agent(conn, org_a, account_id, "agent-a")
            draft_id = await _agent_version(conn, org_a, agent_id, 1)
        async with db_engine.begin() as conn:
            await conn.execute(text("DELETE FROM agent_versions WHERE id = :id"), {"id": str(draft_id)})
        async with db_engine.connect() as conn:
            remaining = (await conn.execute(text("SELECT count(*) FROM agent_versions WHERE id = :id"), {"id": str(draft_id)})).scalar_one()
        assert remaining == 0


async def test_snippet_versions_are_immutable(db_engine: AsyncEngine) -> None:
    async with _two_orgs(db_engine) as (org_a, _org_b, _account_id):
        async with db_engine.begin() as conn:
            snippet_id = await _snippet(conn, org_a, "immutable")
            version_id = await _snippet_version(conn, org_a, snippet_id)
        with pytest.raises(DBAPIError):
            async with db_engine.begin() as conn:
                await conn.execute(text("UPDATE snippet_versions SET body = 'tamper' WHERE id = :id"), {"id": str(version_id)})
        with pytest.raises(DBAPIError):
            async with db_engine.begin() as conn:
                await conn.execute(text("DELETE FROM snippet_versions WHERE id = :id"), {"id": str(version_id)})


async def test_child_rows_are_write_once_once_parent_is_published(db_engine: AsyncEngine) -> None:
    async with _two_orgs(db_engine) as (org_a, _org_b, account_id):
        async with db_engine.begin() as conn:
            agent_id = await _agent(conn, org_a, account_id, "agent-a")
            version_id = await _agent_version(conn, org_a, agent_id, 1)
            snippet_id = await _snippet(conn, org_a, "snippet-a")
            snippet_version_id = await _snippet_version(conn, org_a, snippet_id)
            server_id = await _mcp_server(conn, org_a)
            second_server_id = await _mcp_server(conn, org_a)
            await conn.execute(
                text("INSERT INTO agent_version_snippets (id, organisation_id, agent_version_id, snippet_version_id, mode, target_key, ordinal) VALUES (:id, :oid, :vid, :svid, 'include', 'role.base', 0)"),
                {"id": str(uuid.uuid4()), "oid": str(org_a), "vid": str(version_id), "svid": str(snippet_version_id)},
            )
            await conn.execute(
                text("INSERT INTO agent_version_files (id, organisation_id, agent_version_id, path, content, sha256) VALUES (:id, :oid, :vid, 'skill/demo/SKILL.md', 'body', :sha)"),
                {"id": str(uuid.uuid4()), "oid": str(org_a), "vid": str(version_id), "sha": "d" * 64},
            )
            await conn.execute(
                text("INSERT INTO agent_version_mcp_servers (id, organisation_id, agent_version_id, mcp_server_id) VALUES (:id, :oid, :vid, :sid)"),
                {"id": str(uuid.uuid4()), "oid": str(org_a), "vid": str(version_id), "sid": str(server_id)},
            )
            await conn.execute(
                text("INSERT INTO agent_version_secret_refs (id, organisation_id, agent_version_id, env_var, secret_key) VALUES (:id, :oid, :vid, 'OPENAI_API_KEY', 'secretref://openai-key')"),
                {"id": str(uuid.uuid4()), "oid": str(org_a), "vid": str(version_id)},
            )
            await conn.execute(
                text("INSERT INTO agent_version_snippets (id, organisation_id, agent_version_id, snippet_version_id, mode, target_key, ordinal) VALUES (:id, :oid, :vid, :svid, 'include', 'role.draft', 1)"),
                {"id": str(uuid.uuid4()), "oid": str(org_a), "vid": str(version_id), "svid": str(snippet_version_id)},
            )
            await conn.execute(
                text("UPDATE agent_version_snippets SET mode = 'append' WHERE agent_version_id = :vid AND target_key = 'role.draft'"),
                {"vid": str(version_id)},
            )
            await conn.execute(
                text("DELETE FROM agent_version_snippets WHERE agent_version_id = :vid AND target_key = 'role.draft'"),
                {"vid": str(version_id)},
            )
            await conn.execute(
                text("INSERT INTO agent_version_files (id, organisation_id, agent_version_id, path, content, sha256) VALUES (:id, :oid, :vid, 'skill/draft.md', 'body', :sha)"),
                {"id": str(uuid.uuid4()), "oid": str(org_a), "vid": str(version_id), "sha": "d" * 64},
            )
            await conn.execute(
                text("UPDATE agent_version_files SET content = 'draft edit' WHERE agent_version_id = :vid AND path = 'skill/draft.md'"),
                {"vid": str(version_id)},
            )
            await conn.execute(
                text("DELETE FROM agent_version_files WHERE agent_version_id = :vid AND path = 'skill/draft.md'"),
                {"vid": str(version_id)},
            )
            await conn.execute(
                text("INSERT INTO agent_version_mcp_servers (id, organisation_id, agent_version_id, mcp_server_id) VALUES (:id, :oid, :vid, :sid)"),
                {"id": str(uuid.uuid4()), "oid": str(org_a), "vid": str(version_id), "sid": str(second_server_id)},
            )
            await conn.execute(
                text("UPDATE agent_version_mcp_servers SET tools_hash = :hash WHERE agent_version_id = :vid AND mcp_server_id = :sid"),
                {"vid": str(version_id), "sid": str(second_server_id), "hash": "e" * 64},
            )
            await conn.execute(
                text("DELETE FROM agent_version_mcp_servers WHERE agent_version_id = :vid AND mcp_server_id = :sid"),
                {"vid": str(version_id), "sid": str(second_server_id)},
            )
            await conn.execute(
                text("INSERT INTO agent_version_secret_refs (id, organisation_id, agent_version_id, env_var, secret_key) VALUES (:id, :oid, :vid, 'DRAFT_KEY', 'secretref://draft-key')"),
                {"id": str(uuid.uuid4()), "oid": str(org_a), "vid": str(version_id)},
            )
            await conn.execute(
                text("UPDATE agent_version_secret_refs SET purpose = 'draft edit' WHERE agent_version_id = :vid AND env_var = 'DRAFT_KEY'"),
                {"vid": str(version_id)},
            )
            await conn.execute(
                text("DELETE FROM agent_version_secret_refs WHERE agent_version_id = :vid AND env_var = 'DRAFT_KEY'"),
                {"vid": str(version_id)},
            )
            await conn.execute(
                text("UPDATE agent_versions SET status = 'published', resolved_json = '{}'::jsonb, resolved_digest = :rd, bundle_text = '{}', bundle_digest = :bd, published_at = CURRENT_TIMESTAMP WHERE id = :id"),
                {"id": str(version_id), "rd": "b" * 64, "bd": "c" * 64},
            )
        updates = (
            "UPDATE agent_version_snippets SET mode = 'append' WHERE agent_version_id = :vid",
            "UPDATE agent_version_files SET content = 'tamper' WHERE agent_version_id = :vid",
            "UPDATE agent_version_mcp_servers SET tools_hash = :hash WHERE agent_version_id = :vid",
            "UPDATE agent_version_secret_refs SET purpose = 'tamper' WHERE agent_version_id = :vid",
        )
        for statement in updates:
            with pytest.raises(DBAPIError):
                async with db_engine.begin() as conn:
                    await conn.execute(text(statement), {"vid": str(version_id), "hash": "e" * 64})
        deletes = (
            "DELETE FROM agent_version_snippets WHERE agent_version_id = :vid",
            "DELETE FROM agent_version_files WHERE agent_version_id = :vid",
            "DELETE FROM agent_version_mcp_servers WHERE agent_version_id = :vid",
            "DELETE FROM agent_version_secret_refs WHERE agent_version_id = :vid",
        )
        for statement in deletes:
            with pytest.raises(DBAPIError):
                async with db_engine.begin() as conn:
                    await conn.execute(text(statement), {"vid": str(version_id)})
        inserts = (
            (
                "INSERT INTO agent_version_snippets (id, organisation_id, agent_version_id, snippet_version_id, mode, target_key, ordinal) VALUES (:id, :oid, :vid, :svid, 'include', 'role.other', 1)",
                {"svid": str(snippet_version_id)},
            ),
            (
                "INSERT INTO agent_version_files (id, organisation_id, agent_version_id, path, content, sha256) VALUES (:id, :oid, :vid, 'skill/other.md', 'body', :sha)",
                {"sha": "d" * 64},
            ),
            (
                "INSERT INTO agent_version_mcp_servers (id, organisation_id, agent_version_id, mcp_server_id) VALUES (:id, :oid, :vid, :sid)",
                {"sid": str(second_server_id)},
            ),
            (
                "INSERT INTO agent_version_secret_refs (id, organisation_id, agent_version_id, env_var, secret_key) VALUES (:id, :oid, :vid, 'OTHER_KEY', 'secretref://other-key')",
                {},
            ),
        )
        for statement, extra in inserts:
            with pytest.raises(DBAPIError):
                async with db_engine.begin() as conn:
                    await conn.execute(text(statement), {"id": str(uuid.uuid4()), "oid": str(org_a), "vid": str(version_id), **extra})


async def test_snippet_folder_cycle_and_self_parent_are_rejected(db_engine: AsyncEngine) -> None:
    async with _two_orgs(db_engine) as (org_a, _org_b, _account_id):
        root_id = uuid.uuid4()
        child_id = uuid.uuid4()
        grandchild_id = uuid.uuid4()
        async with db_engine.begin() as conn:
            await conn.execute(
                text("INSERT INTO snippet_folders (id, organisation_id, workspace_id, name, parent_id) VALUES (:id, :oid, test_default_workspace(:oid), 'Root', NULL)"),
                {"id": str(root_id), "oid": str(org_a)},
            )
            await conn.execute(
                text("INSERT INTO snippet_folders (id, organisation_id, workspace_id, name, parent_id) VALUES (:id, :oid, test_default_workspace(:oid), 'Child', :pid)"),
                {"id": str(child_id), "oid": str(org_a), "pid": str(root_id)},
            )
            await conn.execute(
                text("INSERT INTO snippet_folders (id, organisation_id, workspace_id, name, parent_id) VALUES (:id, :oid, test_default_workspace(:oid), 'Grandchild', :pid)"),
                {"id": str(grandchild_id), "oid": str(org_a), "pid": str(child_id)},
            )
        with pytest.raises(DBAPIError):
            async with db_engine.begin() as conn:
                await conn.execute(
                    text("UPDATE snippet_folders SET parent_id = :pid WHERE id = :id"),
                    {"id": str(root_id), "pid": str(grandchild_id)},
                )
        with pytest.raises(DBAPIError):
            async with db_engine.begin() as conn:
                await conn.execute(
                    text("UPDATE snippet_folders SET parent_id = :pid WHERE id = :id"),
                    {"id": str(child_id), "pid": str(child_id)},
                )


async def test_live_folder_name_and_case_insensitive_file_path_are_unique(db_engine: AsyncEngine) -> None:
    async with _two_orgs(db_engine) as (org_a, _org_b, account_id):
        async with db_engine.begin() as conn:
            await conn.execute(
                text("INSERT INTO snippet_folders (id, organisation_id, workspace_id, name, deleted_at) VALUES (:id, :oid, test_default_workspace(:oid), 'Docs', CURRENT_TIMESTAMP)"),
                {"id": str(uuid.uuid4()), "oid": str(org_a)},
            )
            await conn.execute(
                text("INSERT INTO snippet_folders (id, organisation_id, workspace_id, name) VALUES (:id, :oid, test_default_workspace(:oid), 'Docs')"),
                {"id": str(uuid.uuid4()), "oid": str(org_a)},
            )
            agent_id = await _agent(conn, org_a, account_id, "agent-a")
            version_id = await _agent_version(conn, org_a, agent_id, 1)
            await conn.execute(
                text("INSERT INTO agent_version_files (id, organisation_id, agent_version_id, path, content, sha256) VALUES (:id, :oid, :vid, 'skill/demo/SKILL.md', 'body', :sha)"),
                {"id": str(uuid.uuid4()), "oid": str(org_a), "vid": str(version_id), "sha": "d" * 64},
            )
        with pytest.raises(IntegrityError):
            async with db_engine.begin() as conn:
                await conn.execute(
                    text("INSERT INTO snippet_folders (id, organisation_id, workspace_id, name) VALUES (:id, :oid, test_default_workspace(:oid), 'docs')"),
                    {"id": str(uuid.uuid4()), "oid": str(org_a)},
                )
        with pytest.raises(IntegrityError):
            async with db_engine.begin() as conn:
                await conn.execute(
                    text("INSERT INTO agent_version_files (id, organisation_id, agent_version_id, path, content, sha256) VALUES (:id, :oid, :vid, 'SKILL/DEMO/skill.md', 'body', :sha)"),
                    {"id": str(uuid.uuid4()), "oid": str(org_a), "vid": str(version_id), "sha": "d" * 64},
                )


async def test_agent_slug_is_unique_per_org_and_kind_defaults_inline(db_engine: AsyncEngine) -> None:
    async with _two_orgs(db_engine) as (org_a, org_b, account_id):
        async with db_engine.begin() as conn:
            agent_id = await _agent(conn, org_a, account_id, "reviewer")
            row = (await conn.execute(text("SELECT kind FROM agents WHERE id = :id"), {"id": str(agent_id)})).one()
            assert row[0] == "inline_llm"
            await _agent(conn, org_b, account_id, "reviewer")
        with pytest.raises(IntegrityError):
            async with db_engine.begin() as conn:
                await _agent(conn, org_a, account_id, "reviewer")
        async with db_engine.begin() as conn:
            await conn.execute(text("UPDATE agents SET deleted_at = CURRENT_TIMESTAMP WHERE id = :id"), {"id": str(agent_id)})
            await _agent(conn, org_a, account_id, "reviewer")


async def test_secret_ref_accepts_reference_and_rejects_literal(db_engine: AsyncEngine) -> None:
    async with _two_orgs(db_engine) as (org_a, _org_b, account_id):
        async with db_engine.begin() as conn:
            agent_id = await _agent(conn, org_a, account_id, "agent-a")
            version_id = await _agent_version(conn, org_a, agent_id, 1)
            await conn.execute(
                text("INSERT INTO agent_version_secret_refs (id, organisation_id, agent_version_id, env_var, secret_key) VALUES (:id, :oid, :vid, 'OPENAI_API_KEY', 'secretref://openai-key')"),
                {"id": str(uuid.uuid4()), "oid": str(org_a), "vid": str(version_id)},
            )
        for bad_key in ("literal-secret", "secretref://bad key", "secretref://bad/key", "secretref://line\nbreak"):
            with pytest.raises(IntegrityError):
                async with db_engine.begin() as conn:
                    await conn.execute(
                        text("INSERT INTO agent_version_secret_refs (id, organisation_id, agent_version_id, env_var, secret_key) VALUES (:id, :oid, :vid, 'OTHER_KEY', :key)"),
                        {"id": str(uuid.uuid4()), "oid": str(org_a), "vid": str(version_id), "key": bad_key},
                    )


async def test_rls_isolates_new_tables_across_organisations(
    db_engine: AsyncEngine,
    app_engine: AsyncEngine,
) -> None:
    async with _two_orgs(db_engine) as (org_a, org_b, account_id):
        async with db_engine.begin() as conn:
            agent_a = await _agent(conn, org_a, account_id, "agent-a")
            agent_b = await _agent(conn, org_b, account_id, "agent-b")
            version_a = await _agent_version(conn, org_a, agent_a)
            await _agent_version(conn, org_b, agent_b)
            await _snippet(conn, org_a, "snippet-a")
            await _snippet(conn, org_b, "snippet-b")

        async with app_engine.begin() as conn:
            await conn.execute(text("SELECT set_config('app.organisation_id', :oid, true)"), {"oid": str(org_a)})
            agents_seen = (await conn.execute(text("SELECT id FROM agents"))).scalars().all()
            versions_seen = (await conn.execute(text("SELECT id FROM agent_versions"))).scalars().all()
            snippets_seen = (await conn.execute(text("SELECT slug FROM snippets"))).scalars().all()
        assert [str(row) for row in agents_seen] == [str(agent_a)]
        assert [str(row) for row in versions_seen] == [str(version_a)]
        assert list(snippets_seen) == ["snippet-a"]

        async with app_engine.begin() as conn:
            await conn.execute(text("SELECT set_config('app.organisation_id', :oid, true)"), {"oid": str(org_a)})
            agents_unscoped = (await conn.execute(text("SELECT id FROM agents WHERE id = :id"), {"id": str(agent_b)})).all()
        assert not agents_unscoped

        async with app_engine.connect() as conn:
            transaction = await conn.begin()
            await conn.execute(text("SELECT set_config('app.organisation_id', :oid, true)"), {"oid": str(org_a)})
            with pytest.raises(DBAPIError):
                await conn.execute(
                    text("INSERT INTO snippet_folders (id, organisation_id, workspace_id, name) VALUES (:id, :oid, test_default_workspace(:oid), 'Cross')"),
                    {"id": str(uuid.uuid4()), "oid": str(org_b)},
                )
            await transaction.rollback()


async def test_rls_unset_org_context_returns_no_rows(db_engine: AsyncEngine, app_engine: AsyncEngine) -> None:
    async with _two_orgs(db_engine) as (org_a, _org_b, account_id):
        async with db_engine.begin() as conn:
            agent_id = await _agent(conn, org_a, account_id, "agent-a")
            await _agent_version(conn, org_a, agent_id)
        async with app_engine.begin() as conn:
            seen = (await conn.execute(text("SELECT id FROM agent_versions"))).all()
        assert not seen


async def test_cross_org_tenant_guards_reject_foreign_folder_backend_and_schema(db_engine: AsyncEngine) -> None:
    async with _two_orgs(db_engine) as (org_a, org_b, account_id):
        async with db_engine.begin() as conn:
            folder_b = uuid.uuid4()
            await conn.execute(
                text("INSERT INTO snippet_folders (id, organisation_id, workspace_id, name) VALUES (:id, :oid, test_default_workspace(:oid), 'Foreign')"),
                {"id": str(folder_b), "oid": str(org_b)},
            )
            folder_a = uuid.uuid4()
            await conn.execute(
                text("INSERT INTO snippet_folders (id, organisation_id, workspace_id, name) VALUES (:id, :oid, test_default_workspace(:oid), 'Local')"),
                {"id": str(folder_a), "oid": str(org_a)},
            )
            backend_b = await _model_backend(conn, org_b, account_id)
            schema_b = await _parameter_schema(conn, org_b, account_id)
            backend_a = await _model_backend(conn, org_a, account_id)
            schema_a = await _parameter_schema(conn, org_a, account_id)
            agent_a = await _agent(conn, org_a, account_id, "agent-a")
        with pytest.raises(DBAPIError):
            async with db_engine.begin() as conn:
                await conn.execute(
                    text("INSERT INTO snippets (id, organisation_id, folder_id, name, slug, kind, workspace_id) VALUES (:id, :oid, :fid, 'Cross', 'cross', 'guidance', test_default_workspace(:oid))"),
                    {"id": str(uuid.uuid4()), "oid": str(org_a), "fid": str(folder_b)},
                )
        with pytest.raises(DBAPIError):
            async with db_engine.begin() as conn:
                await conn.execute(
                    text("INSERT INTO agent_versions (id, organisation_id, agent_id, version_no, status, kind, source, model_backend_id, required_environment_capabilities, permissions_json) VALUES (:id, :oid, :aid, 1, 'draft', 'inline_llm', 'authored', :bid, '[]'::jsonb, '{}'::jsonb)"),
                    {"id": str(uuid.uuid4()), "oid": str(org_a), "aid": str(agent_a), "bid": str(backend_b)},
                )
        with pytest.raises(DBAPIError):
            async with db_engine.begin() as conn:
                await conn.execute(
                    text("INSERT INTO agent_versions (id, organisation_id, agent_id, version_no, status, kind, source, parameter_schema_id, required_environment_capabilities, permissions_json) VALUES (:id, :oid, :aid, 1, 'draft', 'inline_llm', 'authored', :sid, '[]'::jsonb, '{}'::jsonb)"),
                    {"id": str(uuid.uuid4()), "oid": str(org_a), "aid": str(agent_a), "sid": str(schema_b)},
                )
        async with db_engine.begin() as conn:
            await conn.execute(
                text("INSERT INTO snippets (id, organisation_id, folder_id, name, slug, kind, workspace_id) VALUES (:id, :oid, :fid, 'Local', 'local', 'guidance', test_default_workspace(:oid))"),
                {"id": str(uuid.uuid4()), "oid": str(org_a), "fid": str(folder_a)},
            )
            await conn.execute(
                text(
                    "INSERT INTO agent_versions (id, organisation_id, agent_id, version_no, status, kind, source, model_backend_id, "
                    "parameter_schema_id, required_environment_capabilities, permissions_json) "
                    "VALUES (:id, :oid, :aid, 2, 'draft', 'inline_llm', 'authored', :bid, :sid, '[]'::jsonb, '{}'::jsonb)"
                ),
                {"id": str(uuid.uuid4()), "oid": str(org_a), "aid": str(agent_a), "bid": str(backend_a), "sid": str(schema_a)},
            )


async def test_parent_version_must_be_published_and_cannot_be_archived_with_a_child(db_engine: AsyncEngine) -> None:
    async with _two_orgs(db_engine) as (org_a, _org_b, account_id):
        async with db_engine.begin() as conn:
            agent_id = await _agent(conn, org_a, account_id, "agent-a")
            parent_id = await _agent_version(conn, org_a, agent_id, 1)
        with pytest.raises(DBAPIError):
            async with db_engine.begin() as conn:
                await conn.execute(
                    text("INSERT INTO agent_versions (id, organisation_id, agent_id, version_no, status, kind, source, parent_version_id, required_environment_capabilities, permissions_json) VALUES (:id, :oid, :aid, 2, 'draft', 'inline_llm', 'authored', :pid, '[]'::jsonb, '{}'::jsonb)"),
                    {"id": str(uuid.uuid4()), "oid": str(org_a), "aid": str(agent_id), "pid": str(parent_id)},
                )
        async with db_engine.begin() as conn:
            await conn.execute(
                text("UPDATE agent_versions SET status = 'published', resolved_json = '{}'::jsonb, resolved_digest = :rd, bundle_text = '{}', bundle_digest = :bd, published_at = CURRENT_TIMESTAMP WHERE id = :id"),
                {"id": str(parent_id), "rd": "b" * 64, "bd": "c" * 64},
            )
        child_id = uuid.uuid4()
        async with db_engine.begin() as conn:
            await conn.execute(
                text("INSERT INTO agent_versions (id, organisation_id, agent_id, version_no, status, kind, source, parent_version_id, required_environment_capabilities, permissions_json) VALUES (:id, :oid, :aid, 2, 'draft', 'inline_llm', 'authored', :pid, '[]'::jsonb, '{}'::jsonb)"),
                {"id": str(child_id), "oid": str(org_a), "aid": str(agent_id), "pid": str(parent_id)},
            )
        with pytest.raises(DBAPIError):
            async with db_engine.begin() as conn:
                await conn.execute(
                    text("UPDATE agent_versions SET status = 'archived' WHERE id = :id"),
                    {"id": str(parent_id)},
                )
        async with db_engine.begin() as conn:
            await conn.execute(text("DELETE FROM agent_versions WHERE id = :id"), {"id": str(child_id)})
        async with db_engine.begin() as conn:
            await conn.execute(
                text("UPDATE agent_versions SET status = 'archived' WHERE id = :id"),
                {"id": str(parent_id)},
            )
        async with db_engine.connect() as conn:
            parent_status = (await conn.execute(text("SELECT status FROM agent_versions WHERE id = :id"), {"id": str(parent_id)})).scalar_one()
        assert parent_status == "archived"


async def test_agent_version_snippet_override_remove_partial_unique_on_postgres(db_engine: AsyncEngine) -> None:
    async with _two_orgs(db_engine) as (org_a, _org_b, account_id):
        async with db_engine.begin() as conn:
            agent_id = await _agent(conn, org_a, account_id, "agent-a")
            version_id = await _agent_version(conn, org_a, agent_id, 1)
            snippet_id = await _snippet(conn, org_a, "snippet-a")
            snippet_version_id = await _snippet_version(conn, org_a, snippet_id)
            await conn.execute(
                text("INSERT INTO agent_version_snippets (id, organisation_id, agent_version_id, snippet_version_id, mode, target_key, ordinal) VALUES (:id, :oid, :vid, :svid, 'override', 'role.primary', 0)"),
                {"id": str(uuid.uuid4()), "oid": str(org_a), "vid": str(version_id), "svid": str(snippet_version_id)},
            )
        with pytest.raises(IntegrityError):
            async with db_engine.begin() as conn:
                await conn.execute(
                    text("INSERT INTO agent_version_snippets (id, organisation_id, agent_version_id, snippet_version_id, mode, target_key, ordinal) VALUES (:id, :oid, :vid, :svid, 'remove', 'role.primary', 1)"),
                    {"id": str(uuid.uuid4()), "oid": str(org_a), "vid": str(version_id), "svid": str(snippet_version_id)},
                )


async def test_org_hard_delete_cascades_through_farna_agents_rows(db_engine: AsyncEngine) -> None:
    async with _two_orgs(db_engine) as (org_a, _org_b, account_id):
        async with db_engine.begin() as conn:
            snippet_id = await _snippet(conn, org_a, "cascade")
            await _snippet_version(conn, org_a, snippet_id)
            agent_id = await _agent(conn, org_a, account_id, "cascade")
            version_id = await _agent_version(conn, org_a, agent_id, 1)
            await conn.execute(
                text("INSERT INTO agent_version_files (id, organisation_id, agent_version_id, path, content, sha256) VALUES (:id, :oid, :vid, 'skill/demo/SKILL.md', 'body', :sha)"),
                {"id": str(uuid.uuid4()), "oid": str(org_a), "vid": str(version_id), "sha": "d" * 64},
            )
            await conn.execute(
                text("UPDATE agent_versions SET status = 'published', resolved_json = '{}'::jsonb, resolved_digest = :rd, bundle_text = '{}', bundle_digest = :bd, published_at = CURRENT_TIMESTAMP WHERE id = :vid"),
                {"vid": str(version_id), "rd": "b" * 64, "bd": "c" * 64},
            )
            await conn.execute(
                text("UPDATE agents SET current_version_id = :vid WHERE id = :id"),
                {"vid": str(version_id), "id": str(agent_id)},
            )
        async with db_engine.begin() as conn:
            await conn.execute(text("DELETE FROM organisations WHERE id = :oid"), {"oid": str(org_a)})
        async with db_engine.connect() as conn:
            statements = (
                "SELECT count(*) FROM snippets WHERE organisation_id = :oid",
                "SELECT count(*) FROM snippet_versions WHERE organisation_id = :oid",
                "SELECT count(*) FROM agents WHERE organisation_id = :oid",
                "SELECT count(*) FROM agent_versions WHERE organisation_id = :oid",
                "SELECT count(*) FROM agent_version_files WHERE organisation_id = :oid",
            )
            for statement in statements:
                remaining = (await conn.execute(text(statement), {"oid": str(org_a)})).scalar_one()
                assert remaining == 0


async def test_new_tables_enable_and_force_rls(db_engine: AsyncEngine) -> None:
    async with db_engine.connect() as conn:
        class_rows = (await conn.execute(text("SELECT relname, relrowsecurity, relforcerowsecurity FROM pg_class WHERE relkind = 'r'"))).all()
        policy_rows = (await conn.execute(text("SELECT tablename FROM pg_policies WHERE policyname = 'rls_org_isolation'"))).all()
    class_state = {row[0]: (row[1], row[2]) for row in class_rows}
    policy_tables = {row[0] for row in policy_rows}
    for table in _NEW_TABLES:
        assert table in class_state
        assert class_state[table][0] is True
        assert class_state[table][1] is True
        assert table in policy_tables


async def test_rls_isolates_all_new_tables_across_organisations(db_engine: AsyncEngine, app_engine: AsyncEngine) -> None:
    async with _two_orgs(db_engine) as (org_a, org_b, account_id):
        async with db_engine.begin() as conn:
            for org_id in (org_a, org_b):
                folder_id = uuid.uuid4()
                await conn.execute(
                    text("INSERT INTO snippet_folders (id, organisation_id, workspace_id, name) VALUES (:id, :oid, test_default_workspace(:oid), 'Folder')"),
                    {"id": str(folder_id), "oid": str(org_id)},
                )
                snippet_id = await _snippet(conn, org_id, f"snippet-{org_id.hex[:8]}")
                snippet_version_id = await _snippet_version(conn, org_id, snippet_id)
                tag_id = uuid.uuid4()
                await conn.execute(
                    text("INSERT INTO tags (id, organisation_id, name) VALUES (:id, :oid, 'shared-tag')"),
                    {"id": str(tag_id), "oid": str(org_id)},
                )
                await conn.execute(
                    text("INSERT INTO snippet_tags (id, organisation_id, snippet_id, tag_id) VALUES (:id, :oid, :sid, :tid)"),
                    {"id": str(uuid.uuid4()), "oid": str(org_id), "sid": str(snippet_id), "tid": str(tag_id)},
                )
                agent_id = await _agent(conn, org_id, account_id, f"agent-{org_id.hex[:8]}")
                version_id = await _agent_version(conn, org_id, agent_id, 1)
                server_id = await _mcp_server(conn, org_id)
                await conn.execute(
                    text("INSERT INTO agent_version_snippets (id, organisation_id, agent_version_id, snippet_version_id, mode, target_key, ordinal) VALUES (:id, :oid, :vid, :svid, 'include', 'role.base', 0)"),
                    {"id": str(uuid.uuid4()), "oid": str(org_id), "vid": str(version_id), "svid": str(snippet_version_id)},
                )
                await conn.execute(
                    text("INSERT INTO agent_version_files (id, organisation_id, agent_version_id, path, content, sha256) VALUES (:id, :oid, :vid, 'skill/demo/SKILL.md', 'body', :sha)"),
                    {"id": str(uuid.uuid4()), "oid": str(org_id), "vid": str(version_id), "sha": "d" * 64},
                )
                await conn.execute(
                    text("INSERT INTO agent_version_mcp_servers (id, organisation_id, agent_version_id, mcp_server_id) VALUES (:id, :oid, :vid, :sid)"),
                    {"id": str(uuid.uuid4()), "oid": str(org_id), "vid": str(version_id), "sid": str(server_id)},
                )
                await conn.execute(
                    text("INSERT INTO agent_version_secret_refs (id, organisation_id, agent_version_id, env_var, secret_key) VALUES (:id, :oid, :vid, 'OPENAI_API_KEY', 'secretref://openai-key')"),
                    {"id": str(uuid.uuid4()), "oid": str(org_id), "vid": str(version_id)},
                )
        count_queries = (
            "SELECT count(*) FROM snippet_folders",
            "SELECT count(*) FROM snippets",
            "SELECT count(*) FROM snippet_versions",
            "SELECT count(*) FROM tags",
            "SELECT count(*) FROM snippet_tags",
            "SELECT count(*) FROM agent_versions",
            "SELECT count(*) FROM agent_version_snippets",
            "SELECT count(*) FROM agent_version_files",
            "SELECT count(*) FROM agent_version_mcp_servers",
            "SELECT count(*) FROM agent_version_secret_refs",
        )
        for org_id in (org_a, org_b):
            async with app_engine.begin() as conn:
                await conn.execute(text("SELECT set_config('app.organisation_id', :oid, true)"), {"oid": str(org_id)})
                for query in count_queries:
                    count = (await conn.execute(text(query))).scalar_one()
                    assert count == 1


async def test_account_hard_delete_nullifies_immutable_version_attribution(db_engine: AsyncEngine) -> None:
    async with _two_orgs(db_engine) as (org_a, _org_b, agent_account):
        async with db_engine.begin() as conn:
            attributor = await _account(conn)
            snippet_id = await _snippet(conn, org_a, "attributed")
            snippet_version_id = await _snippet_version(conn, org_a, snippet_id, created_by=attributor)
            agent_id = await _agent(conn, org_a, agent_account, "attributed-agent")
            version_id = await _agent_version(conn, org_a, agent_id, 1, status="published", created_by=attributor, published_by=attributor)
        with pytest.raises(DBAPIError):
            async with db_engine.begin() as conn:
                await conn.execute(text("UPDATE snippet_versions SET created_by = NULL WHERE id = :id"), {"id": str(snippet_version_id)})
        with pytest.raises(DBAPIError):
            async with db_engine.begin() as conn:
                await conn.execute(text("UPDATE agent_versions SET created_by = NULL WHERE id = :id"), {"id": str(version_id)})
        async with db_engine.begin() as conn:
            await conn.execute(text("DELETE FROM accounts WHERE id = :id"), {"id": str(attributor)})
        async with db_engine.connect() as conn:
            snippet_created_by = (await conn.execute(text("SELECT created_by FROM snippet_versions WHERE id = :id"), {"id": str(snippet_version_id)})).scalar_one()
            agent_attribution = (await conn.execute(text("SELECT created_by, published_by FROM agent_versions WHERE id = :id"), {"id": str(version_id)})).one()
        assert snippet_created_by is None
        assert agent_attribution[0] is None
        assert agent_attribution[1] is None


async def test_agents_current_version_composite_fk_rejects_foreign_and_missing(db_engine: AsyncEngine) -> None:
    async with _two_orgs(db_engine) as (org_a, org_b, account_id):
        async with db_engine.begin() as conn:
            agent_a = await _agent(conn, org_a, account_id, "agent-a")
            other_agent_a = await _agent(conn, org_a, account_id, "other-agent-a")
            agent_b = await _agent(conn, org_b, account_id, "agent-b")
            version_b = await _agent_version(conn, org_b, agent_b, 1, status="published")
            other_version_a = await _agent_version(conn, org_a, other_agent_a, 1, status="published")
            version_a = await _agent_version(conn, org_a, agent_a, 1, status="published")
        with pytest.raises(DBAPIError):
            async with db_engine.begin() as conn:
                await conn.execute(text("UPDATE agents SET current_version_id = :vid WHERE id = :id"), {"vid": str(version_b), "id": str(agent_a)})
        with pytest.raises(DBAPIError):
            async with db_engine.begin() as conn:
                await conn.execute(text("UPDATE agents SET current_version_id = :vid WHERE id = :id"), {"vid": str(other_version_a), "id": str(agent_a)})
        with pytest.raises(DBAPIError):
            async with db_engine.begin() as conn:
                await conn.execute(text("UPDATE agents SET current_version_id = :vid WHERE id = :id"), {"vid": str(uuid.uuid4()), "id": str(agent_a)})
        async with db_engine.begin() as conn:
            await conn.execute(text("UPDATE agents SET current_version_id = :vid WHERE id = :id"), {"vid": str(version_a), "id": str(agent_a)})
        async with db_engine.connect() as conn:
            stored = (await conn.execute(text("SELECT current_version_id FROM agents WHERE id = :id"), {"id": str(agent_a)})).scalar_one()
        assert str(stored) == str(version_a)


async def test_agent_kind_checks_on_postgres(db_engine: AsyncEngine) -> None:
    async with _two_orgs(db_engine) as (org_a, _org_b, account_id):
        statement = "INSERT INTO agents (id, organisation_id, account_id, name, prompt_template, is_executable, prompt_always_visible, prompt_version_history, connector_type_refs, required_environment_capabilities, retry_policy, kind, workspace_id) VALUES (:id, :oid, :aid, 'Bad kind', 'prompt', true, false, '[]'::jsonb, '[]'::jsonb, '[]'::jsonb, '{}'::jsonb, :kind, test_default_workspace(:oid))"  # noqa: E501
        for kind in (None, "other"):
            with pytest.raises(IntegrityError):
                async with db_engine.begin() as conn:
                    await conn.execute(text(statement), {"id": str(uuid.uuid4()), "oid": str(org_a), "aid": str(account_id), "kind": kind})


async def test_agent_version_file_path_shape_rejects_windows_and_drive_paths_on_postgres(db_engine: AsyncEngine) -> None:
    async with _two_orgs(db_engine) as (org_a, _org_b, account_id):
        async with db_engine.begin() as conn:
            agent_id = await _agent(conn, org_a, account_id, "agent-a")
            version_id = await _agent_version(conn, org_a, agent_id, 1)
        statement = "INSERT INTO agent_version_files (id, organisation_id, agent_version_id, path, content, sha256) VALUES (:id, :oid, :vid, :path, 'body', :sha)"
        for bad_path in ("..\\escape", "a\\..\\b", "C:\\file", "C:/file", "\\\\host\\share", "~/file", "a/.. /b", "a/./b", "dir./x", "file.", "a//b", "file$name", "file%name", "dir\t/file"):
            with pytest.raises(IntegrityError):
                async with db_engine.begin() as conn:
                    await conn.execute(text(statement), {"id": str(uuid.uuid4()), "oid": str(org_a), "vid": str(version_id), "path": bad_path, "sha": "d" * 64})


async def test_cross_org_schema_pin_fks_reject_foreign_schema_version(db_engine: AsyncEngine) -> None:
    async with _two_orgs(db_engine) as (org_a, org_b, account_id):
        async with db_engine.begin() as conn:
            foreign_schema_id, foreign_version = await _schema_version(conn, org_b, account_id)
            local_schema_id, local_version = await _schema_version(conn, org_a, account_id)
            agent_a = await _agent(conn, org_a, account_id, "agent-a")
        foreign_statements = (
            "INSERT INTO agent_versions (id, organisation_id, agent_id, version_no, status, kind, source, input_schema_id, "
            "input_schema_version, required_environment_capabilities, permissions_json) "
            "VALUES (:id, :oid, :aid, 1, 'draft', 'inline_llm', 'authored', :sid, :sver, '[]'::jsonb, '{}'::jsonb)",
            "INSERT INTO agent_versions (id, organisation_id, agent_id, version_no, status, kind, source, output_schema_id, "
            "output_schema_version, required_environment_capabilities, permissions_json) "
            "VALUES (:id, :oid, :aid, 1, 'draft', 'inline_llm', 'authored', :sid, :sver, '[]'::jsonb, '{}'::jsonb)",
        )
        for statement in foreign_statements:
            with pytest.raises(IntegrityError):
                async with db_engine.begin() as conn:
                    await conn.execute(text(statement), {"id": str(uuid.uuid4()), "oid": str(org_a), "aid": str(agent_a), "sid": str(foreign_schema_id), "sver": foreign_version})
        async with db_engine.begin() as conn:
            await conn.execute(
                text(
                    "INSERT INTO agent_versions (id, organisation_id, agent_id, version_no, status, kind, source, input_schema_id, "
                    "input_schema_version, output_schema_id, output_schema_version, required_environment_capabilities, permissions_json) "
                    "VALUES (:id, :oid, :aid, 1, 'draft', 'inline_llm', 'authored', :sid, :sver, :sid, :sver, '[]'::jsonb, '{}'::jsonb)"
                ),
                {"id": str(uuid.uuid4()), "oid": str(org_a), "aid": str(agent_a), "sid": str(local_schema_id), "sver": local_version},
            )


async def test_draft_agent_version_cannot_archive_directly(db_engine: AsyncEngine) -> None:
    async with _two_orgs(db_engine) as (org_a, _org_b, account_id):
        async with db_engine.begin() as conn:
            agent_id = await _agent(conn, org_a, account_id, "agent-a")
            version_id = await _agent_version(conn, org_a, agent_id, 1)
        with pytest.raises(DBAPIError):
            async with db_engine.begin() as conn:
                await conn.execute(
                    text("UPDATE agent_versions SET status = 'archived', resolved_json = '{}'::jsonb, resolved_digest = :rd, bundle_text = '{}', bundle_digest = :bd, published_at = CURRENT_TIMESTAMP WHERE id = :id"),
                    {"id": str(version_id), "rd": "b" * 64, "bd": "c" * 64},
                )
        async with db_engine.connect() as conn:
            status = (await conn.execute(text("SELECT status FROM agent_versions WHERE id = :id"), {"id": str(version_id)})).scalar_one()
        assert status == "draft"


async def test_secret_ref_length_boundary(db_engine: AsyncEngine) -> None:
    async with _two_orgs(db_engine) as (org_a, _org_b, account_id):
        async with db_engine.begin() as conn:
            agent_id = await _agent(conn, org_a, account_id, "agent-a")
            version_id = await _agent_version(conn, org_a, agent_id, 1)
            await conn.execute(
                text("INSERT INTO agent_version_secret_refs (id, organisation_id, agent_version_id, env_var, secret_key) VALUES (:id, :oid, :vid, 'MAX_KEY', :key)"),
                {"id": str(uuid.uuid4()), "oid": str(org_a), "vid": str(version_id), "key": "secretref://" + "a" * 243},
            )
        with pytest.raises(IntegrityError):
            async with db_engine.begin() as conn:
                await conn.execute(
                    text("INSERT INTO agent_version_secret_refs (id, organisation_id, agent_version_id, env_var, secret_key) VALUES (:id, :oid, :vid, 'TOO_LONG_KEY', :key)"),
                    {"id": str(uuid.uuid4()), "oid": str(org_a), "vid": str(version_id), "key": "secretref://" + "a" * 244},
                )
